# Copyright 2010 New Relic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
import sys
from pprint import pformat

from newrelic.api.application import application_instance
from newrelic.api.time_trace import current_trace
from newrelic.api.transaction import current_transaction
from newrelic.common.audit_log import audit_log_enabled, audit_log_entry
from newrelic.common.encoding_utils import base64_encode, obfuscate_license_key
from newrelic.common.object_wrapper import wrap_function_wrapper
from newrelic.common.signature import bind_args
from newrelic.core.config import global_settings
from newrelic.core.opentelemetry_supportability import record_opentelemetry_supportability_metric

_logger = logging.getLogger(__name__)

###########################################
#   Context Instrumentation
###########################################


def wrap__load_runtime_context(wrapped, instance, args, kwargs):
    application = application_instance(activate=False)
    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    from opentelemetry.context.contextvars_context import ContextVarsRuntimeContext

    context = ContextVarsRuntimeContext()
    return context


def wrap_get_global_response_propagator(wrapped, instance, args, kwargs):
    from newrelic.api.opentelemetry import opentelemetry_context_propagator

    application = application_instance()
    if not application.active:
        # Force application registration if not already active
        application.activate()

    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    from opentelemetry.instrumentation.propagators import set_global_response_propagator

    set_global_response_propagator(opentelemetry_context_propagator)

    return opentelemetry_context_propagator


def instrument_context_api(module):
    if hasattr(module, "_load_runtime_context"):
        wrap_function_wrapper(module, "_load_runtime_context", wrap__load_runtime_context)


def instrument_global_propagators_api(module):
    if hasattr(module, "get_global_response_propagator"):
        wrap_function_wrapper(module, "get_global_response_propagator", wrap_get_global_response_propagator)


###########################################
#   Trace Instrumentation
###########################################


def wrap_set_tracer_provider(wrapped, instance, args, kwargs):
    # This needs to act as a singleton, like the agent instance.
    # We should initialize the agent here as well, if there is
    # not an instance already.

    application = application_instance()
    if not application.active:
        # Force application registration if not already active
        application.activate()

    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    nr_tracer_provider = application._agent.opentelemetry_tracer_provider(settings)
    return wrapped(nr_tracer_provider)


def wrap_get_tracer_provider(wrapped, instance, args, kwargs):
    # This needs to act as a singleton, like the agent instance.
    # We should initialize the agent here as well, if there is
    # not an instance already.

    application = application_instance()
    if not application.active:
        # Force application registration if not already active
        application.activate()

    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    return application._agent.opentelemetry_tracer_provider(settings)


def wrap_get_custom_headers(wrapped, instance, args, kwargs):
    # Capture all headers now and let New Relic handle
    # filtering, either through attribute filtering or
    # settings like HSM.

    capture_header_env_vars = [
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE",
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE",
    ]

    bound_args = bind_args(wrapped, args, kwargs)
    env_var = bound_args.get("env_var")
    if env_var and (env_var in capture_header_env_vars):
        return [".*"]

    return wrapped(*args, **kwargs)


def wrap_get_current_span(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    trace = current_trace()
    span = wrapped(*args, **kwargs)

    if not transaction:
        return span

    # Do not allow the wrapper to continue if
    # the Hybrid Agent setting is not enabled
    application = application_instance(activate=False)
    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return span

    # If a NR trace does exist, check to see if the current
    # OpenTelemetry span corresponds to the current NR trace.  If so,
    # return the original function's result.
    if span.get_span_context().span_id == int(trace.guid, 16):
        return span

    # If the current OpenTelemetry span does not match the current NR
    # trace, this means that a NR trace was created either
    # manually or through the NR agent.  Either way, the OpenTelemetry
    # API was not used to create a span object.  The Hybrid
    # Agent's Span object creates a NR trace but since the NR
    # trace has already been created, we just need a symbolic
    # OpenTelemetry span to represent it the span object.  A LazySpan
    # will be created.  It will effectively be a NonRecordingSpan
    # with the ability to add custom attributes.

    from opentelemetry import trace as otel_api_trace

    from newrelic.api.opentelemetry import LazySpan

    span_context = otel_api_trace.SpanContext(
        trace_id=int(transaction.trace_id, 16),
        span_id=int(trace.guid, 16),
        is_remote=span.get_span_context().is_remote,
        trace_flags=otel_api_trace.TraceFlags(0x01),
        trace_state=otel_api_trace.TraceState(),
    )

    return LazySpan(span_context, trace)


def wrap_start_internal_or_server_span(wrapped, instance, args, kwargs):
    # We want to take the NR version of the context_carrier
    # and put that into the attributes.  Keep the original
    # context_carrier intact.

    # Do not allow the wrapper to continue if
    # the Hybrid Agent setting is not enabled
    application = application_instance(activate=False)
    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    bound_args = bind_args(wrapped, args, kwargs)
    context_carrier = bound_args.get("context_carrier")
    attributes = bound_args.get("attributes", {})

    if context_carrier:
        if ("HTTP_HOST" in context_carrier) or ("http_version" in context_carrier):
            # This is an HTTP request (WSGI, ASGI, or otherwise)
            if "wsgi.version" in context_carrier:
                attributes["nr.wsgi.environ"] = context_carrier
            elif "asgi" in context_carrier:
                attributes["nr.asgi.scope"] = context_carrier
            else:
                attributes["nr.http.headers"] = context_carrier
        else:
            attributes["nr.nonhttp.headers"] = context_carrier

        bound_args["attributes"] = attributes

    return wrapped(**bound_args)


def wrap__get_span(wrapped, instance, args, kwargs):
    # Do not allow the wrapper to continue if
    # the Hybrid Agent setting is not enabled
    application = application_instance(activate=False)
    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.traces.enabled):
        return wrapped(*args, **kwargs)

    bound_args = bind_args(wrapped, args, kwargs)
    channel = bound_args.get("channel")
    properties = bound_args.get("properties")
    span_kind = bound_args.get("span_kind")
    task_name = bound_args.get("task_name")
    tracer = bound_args.get("tracer")

    properties_to_extract = ("correlation_id", "reply_to", "headers")

    if span_kind == span_kind.PRODUCER:
        # Do nothing special for producer spans
        pass
    elif channel:
        # This is a callback related consumer call
        # if transaction already exists, create trace
        # for callback; else, do not do anything
        tracer._create_consumer_trace = True
    elif not channel:
        # This is a consumer generator call
        # Create a new transaction only.
        # if transaction already exists, a new one
        # will not be created and nothing will occur.
        # This is the current behavior that Kafka has
        tracer._create_consumer_trace = False

    params = {"task_name": task_name}
    for _property in properties_to_extract:
        value = getattr(properties, _property, None)
        if properties and value:
            params[_property] = value

    span = wrapped(*args, **kwargs)
    span.set_attributes(params)

    return span


def instrument_trace_api(module):
    if hasattr(module, "set_tracer_provider"):
        wrap_function_wrapper(module, "set_tracer_provider", wrap_set_tracer_provider)

    if hasattr(module, "get_tracer_provider"):
        wrap_function_wrapper(module, "get_tracer_provider", wrap_get_tracer_provider)

    if hasattr(module, "get_current_span"):
        wrap_function_wrapper(module, "get_current_span", wrap_get_current_span)


def instrument_utils(module):
    if hasattr(module, "_start_internal_or_server_span"):
        wrap_function_wrapper(module, "_start_internal_or_server_span", wrap_start_internal_or_server_span)


def instrument_pika_utils(module):
    if hasattr(module, "_get_span"):
        wrap_function_wrapper(module, "_get_span", wrap__get_span)


def instrument_util_http(module):
    wrap_function_wrapper(module, "get_custom_headers", wrap_get_custom_headers)


###########################################
#   Meter Instrumentation
###########################################

def _has_nr_reader(meter_provider):
    return getattr(meter_provider, "_nr_reader_attached", False) is True


def _subscribe_meter_provider(settings, meter_provider):
    """
    Accounts for a scenario where the meter_provider may have been
    set up but outside of the scope of New Relic's instrumentation.
    """
    if not (hasattr(meter_provider, "_update_resource") and hasattr(meter_provider, "add_metric_reader")):
        # If get_meter_provider() is called before set_meter_provider(),
        # a proxy MeterProvider will be passed in, so we need to exit early.
        return

    # Exit early if a New Relic reader was already attached to this provider.
    if _has_nr_reader(meter_provider):
        return

    # Check to see if there are any values in the include/exclude
    # settings.  If so, print a warning that they cannot be added
    # at this point.
    if settings.opentelemetry.metrics.exclude or settings.opentelemetry.metrics.include:
        _logger.warning(
            "OpenTelemetry metrics include/exclude settings cannot be applied "
            "since MeterProvider has already been initialized outside of the "
            "scope of New Relic's instrumentation."
        )

    application = application_instance()
    if not application.active:
        # Force application registration if not already active
        application.activate()

    from newrelic.api.opentelemetry import meter_provider_resource_and_reader_generator

    # The NR resource is applied by the NR exporter at export time,
    # so the user's MeterProvider resource is left untouched.
    nr_resource, nr_reader = meter_provider_resource_and_reader_generator(settings)

    if not nr_resource or not nr_reader:
        return

    # add_metric_reader() only wires nr_reader into live measurement routing;
    # it does not add it to _metric_readers, which is the list that
    # MeterProvider.shutdown()/force_flush() actually iterate to flush a
    # reader's buffered data.  Without this, nr_reader would only ever export
    # via its own periodic background thread, and anything it buffered would
    # be silently dropped if the process exits before that interval elapses.
    meter_provider.add_metric_reader(nr_reader)
    meter_provider._metric_readers = [*list(meter_provider._metric_readers), nr_reader]
    setattr(meter_provider, "_nr_reader_attached", True)

    if not application._agent._meter_provider:
        application._agent._meter_provider = meter_provider


def wrap_MeterProvider(wrapped, instance, args, kwargs):
    # Only the New Relic specific logic is guarded.  The original call must happen
    # exactly once and outside of any try/except so user errors propagate unchanged.
    application = None
    bound_args = None

    try:
        # We should initialize the agent here as well, if there is
        # not an instance already.
        application = application_instance()
        if not application.active:
            # Force application registration if not already active
            application.activate()

        settings = application.settings or global_settings()

        # Logic to avoid adding duplicate NR metric readers to the MeterProvider
        if (
            not settings or (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled)
        ) and not _has_nr_reader(instance):
            from newrelic.api.opentelemetry import meter_provider_resource_and_reader_generator, views_generator

            nr_resource, nr_reader = meter_provider_resource_and_reader_generator(settings)
            if nr_resource and nr_reader:
                nr_views = views_generator()

                # Before we run __init__ we need to add the following:
                # 1) New Relic specific metric reader to arg
                # 2) Included and excluded metrics as defined by the settings
                bound_args = bind_args(wrapped, args, kwargs)
                metric_readers = bound_args.get("metric_readers", None)
                bound_args["metric_readers"] = [nr_reader] if not metric_readers else [nr_reader, *metric_readers]

                views = bound_args.get("views", None)
                bound_args["views"] = nr_views if not views else [*nr_views, *views]
    except Exception:
        _logger.debug("Failed to add New Relic reader to MeterProvider.", exc_info=True)
        bound_args = None

    if bound_args is None:
        return wrapped(*args, **kwargs)

    result = wrapped(**bound_args)

    try:
        setattr(instance, "_nr_reader_attached", True)

        if application._agent._meter_provider is None:
            application._agent._meter_provider = instance
    except Exception:
        _logger.debug("Failed to register MeterProvider with New Relic.", exc_info=True)

    return result


def _record_metrics_supportability_metric(name, value=None, prefix="Supportability/Metrics/Python/OpenTelemetryBridge"):
    try:
        application = application_instance(activate=False)
        settings = application.settings or global_settings()

        if settings and settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled:
            record_opentelemetry_supportability_metric(f"{prefix}/{name}", value, application=application)
    except Exception:
        _logger.debug("Failed to record OpenTelemetry supportability metric %s/%s.", prefix, name, exc_info=True)


def wrap_get_meter(wrapped, instance, args, kwargs):
    _record_metrics_supportability_metric("getMeter")
    return wrapped(*args, **kwargs)


def wrap_Meter_create_instrument(wrapped, instance, args, kwargs):
    _record_metrics_supportability_metric(f"meter/{wrapped.__name__}")
    return wrapped(*args, **kwargs)


def wrap_set_meter_provider(wrapped, instance, args, kwargs):
    try:
        # This needs to act as a singleton, like the agent instance.
        # We should initialize the agent here as well, if there is
        # not an instance already.
        application = application_instance()
        if not application.active:
            # Force application registration if not already active
            application.activate()

        settings = application.settings or global_settings()

        if not settings or (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled):
            bound_args = bind_args(wrapped, args, kwargs)
            meter_provider = bound_args.get("meter_provider")

            if meter_provider is not None:
                _subscribe_meter_provider(settings, meter_provider)
    except Exception:
        _logger.debug("Failed to subscribe MeterProvider to New Relic.", exc_info=True)

    return wrapped(*args, **kwargs)


def wrap_get_meter_provider(wrapped, instance, args, kwargs):
    try:
        # This needs to act as a singleton, like the agent instance.
        # We should initialize the agent here as well, if there is
        # not an instance already.
        application = application_instance()
        if not application.active:
            # Force application registration if not already active
            application.activate()

        settings = application.settings or global_settings()
        enabled = not settings or (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled)
    except Exception:
        _logger.debug("Failed to initialize New Relic for get_meter_provider.", exc_info=True)
        return wrapped(*args, **kwargs)

    meter_provider = wrapped(*args, **kwargs)

    if enabled:
        try:
            if meter_provider and (application._agent._meter_provider is None):
                # Accounts for a scenario where the meter_provider may have been
                # set up but outside of the scope of New Relic's instrumentation.
                _subscribe_meter_provider(settings, meter_provider)
        except Exception:
            _logger.debug("Failed to subscribe MeterProvider to New Relic.", exc_info=True)

    return meter_provider


def _record_output_bytes(byte_count):
    _record_metrics_supportability_metric("Output/Bytes", byte_count, prefix="Supportability/Python/OTLP/Metrics")
    _record_metrics_supportability_metric("Output/Bytes", byte_count, prefix="Supportability/Python/OTLP")


def _is_called_from_otel_instrumentation():
    """Whether `get_meter()` was called by an OpenTelemetry instrumentation library
    (the zero-code case) rather than by user code."""
    try:
        frame = sys._getframe(1)
        while frame is not None:
            module = frame.f_globals.get("__name__", "")
            # Skip over the wrapper machinery and the OpenTelemetry API itself.
            if not module.startswith(("newrelic.", "wrapt", "opentelemetry.metrics")):
                return module.startswith("opentelemetry.instrumentation")
            frame = frame.f_back
    except Exception:
        _logger.debug("Unable to determine the get_meter() caller.", exc_info=True)
    return True  # When unsure, do not warn.


def wrap_get_meter_api(wrapped, instance, args, kwargs):
    bound_args = None

    try:
        application = application_instance()
        if not application.active:
            # Force application registration if not already active
            application.activate()

        settings = application.settings or global_settings()

        if not settings or (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled):
            bound_args = bind_args(wrapped, args, kwargs)
            meter_provider = bound_args.get("meter_provider")

            if not meter_provider and application._agent._meter_provider:
                bound_args["meter_provider"] = meter_provider = application._agent._meter_provider

            if not meter_provider:
                # This accounts for a scenario where the meter_provider
                # is expected to be set up by the OpenTelemetry Agent
                # for library instrumentations/zero code implementations.
                from opentelemetry.metrics import set_meter_provider

                if not _is_called_from_otel_instrumentation():
                    _logger.warning(
                        "`get_meter()` was called before a MeterProvider was set, so the New Relic agent "
                        "is creating and setting the global MeterProvider. If you intended to use your own "
                        "MeterProvider, call `set_meter_provider()` with it, or set it earlier in your code, "
                        "before any call to `get_meter()`. OpenTelemetry only allows the global "
                        "MeterProvider to be set once."
                    )

                try:
                    from opentelemetry.sdk.metrics import MeterProvider

                    meter_provider = MeterProvider()
                except ImportError:
                    _logger.warning("`opentelemetry-sdk` is not installed. Falling back to NoOpMeterProvider.")

                    if application._agent._meter_provider is None:
                        from opentelemetry.metrics import NoOpMeterProvider

                        application._agent._meter_provider = NoOpMeterProvider()

                    meter_provider = application._agent._meter_provider

                set_meter_provider(meter_provider)
                bound_args["meter_provider"] = meter_provider
    except Exception:
        _logger.debug("Failed to set up MeterProvider for get_meter.", exc_info=True)
        bound_args = None

    if bound_args is None:
        return wrapped(*args, **kwargs)

    return wrapped(**bound_args)


def wrap_OTLPHTTPClient_export(wrapped, instance, args, kwargs):
    application = application_instance()
    settings = application.settings or global_settings()

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled):
        return wrapped(*args, **kwargs)

    # Only instrument metrics export requests
    if instance._kind != "metrics":
        return wrapped(*args, **kwargs)

    # Bytes sent to the endpoint: the uncompressed serialized payload. The
    # transport only sees the compressed body, so the size is recorded here.
    # The transport counts the requests made during this export so that
    # retries (which happen inside this call) can be counted too.
    transport = getattr(instance, "_transport", None)
    payload_byte_count = 0
    try:
        bound_args = bind_args(wrapped, args, kwargs)
        payload = bound_args.get("data")
        payload_byte_count = len(payload) if isinstance(payload, (bytes, bytearray)) else 0
        if payload_byte_count:
            _record_output_bytes(payload_byte_count)
        if transport is not None:
            transport._nr_request_count = 0
    except Exception:
        _logger.debug("Failed to record OTLP metrics export payload size.", exc_info=True)

    try:
        result = wrapped(*args, **kwargs)
    finally:
        # Any request beyond the first was a retry, whatever its outcome
        # (connection error, 429, 502, 503, ...).  A retry resends the payload,
        # so it counts towards the bytes sent.  The counter is reset so the
        # next export on this transport starts clean.
        try:
            retries = max(getattr(transport, "_nr_request_count", 0) - 1, 0)
            if transport is not None:
                transport._nr_request_count = 0
            for _ in range(retries):
                _record_metrics_supportability_metric("export/retry")
                if payload_byte_count:
                    _record_output_bytes(payload_byte_count)
        except Exception:
            _logger.debug("Failed to record OTLP metrics export retries.", exc_info=True)

    try:
        if result and result.success:
            _record_metrics_supportability_metric("export/success")
        elif result and not result.success:
            _record_metrics_supportability_metric("export/failure")
    except Exception:
        _logger.debug("Failed to record OTLP metrics export result.", exc_info=True)

    return result


def wrap_HTTPTransport_request(wrapped, instance, args, kwargs):
    try:
        application = application_instance()
        settings = application.settings or global_settings()
    except Exception:
        _logger.debug("Failed to look up settings for OTLP transport request.", exc_info=True)
        return wrapped(*args, **kwargs)

    if settings and not (settings.opentelemetry.enabled and settings.opentelemetry.metrics.enabled):
        return wrapped(*args, **kwargs)

    # Count the requests made during the current export; the export wrapper
    # treats every request after the first as a retry.
    try:
        instance._nr_request_count = getattr(instance, "_nr_request_count", 0) + 1
    except Exception:
        _logger.debug("Failed to count OTLP transport request.", exc_info=True)

    # The OTel exporter bypasses the agent's HTTP clients, so audit here.
    # A response is only logged if its request was.
    audit_log_id = None
    if audit_log_enabled():
        try:
            bound_args = bind_args(wrapped, args, kwargs)
            request_headers = {
                k: obfuscate_license_key(v) if k.lower() == "api-key" else v
                for k, v in (bound_args.get("headers") or {}).items()
            }
            request_body = bound_args.get("data")

            audit_log_id = audit_log_entry(
                url=repr(bound_args.get("url")),
                headers=pformat(request_headers),
                byte_count=repr(len(request_body) if request_body else 0),
                data=base64_encode(request_body),
            )
        except Exception:
            _logger.debug("Failed to write OTLP request to the audit log.", exc_info=True)

    result = wrapped(*args, **kwargs)

    if audit_log_id is None:
        return result

    try:
        response_body = result.content()
        audit_log_entry(
            audit_log_id=audit_log_id,
            status=repr(result.status_code),
            headers=pformat(dict(result.headers())),
            byte_count=repr(len(response_body) if response_body else 0),
            result=f"[{base64_encode(response_body)}]",
        )
    except Exception:
        _logger.debug("Failed to write OTLP response to the audit log.", exc_info=True)

    return result


_meter_create_methods = (
    "create_counter",
    "create_up_down_counter",
    "create_histogram",
    "create_gauge",
    "create_observable_counter",
    "create_observable_up_down_counter",
    "create_observable_gauge",
)


def instrument_MeterProvider(module):
    if hasattr(module, "MeterProvider"):
        wrap_function_wrapper(module, "MeterProvider.__init__", wrap_MeterProvider)
        wrap_function_wrapper(module, "MeterProvider.get_meter", wrap_get_meter)

    if hasattr(module, "Meter"):
        for method_name in _meter_create_methods:
            if hasattr(module.Meter, method_name):
                wrap_function_wrapper(module, f"Meter.{method_name}", wrap_Meter_create_instrument)


def instrument_meter_api(module):
    if hasattr(module, "set_meter_provider"):
        wrap_function_wrapper(module, "set_meter_provider", wrap_set_meter_provider)

    if hasattr(module, "get_meter_provider"):
        wrap_function_wrapper(module, "get_meter_provider", wrap_get_meter_provider)

    if hasattr(module, "get_meter"):
        wrap_function_wrapper(module, "get_meter", wrap_get_meter_api)


def instrument_OTLPHTTPClient(module):
    if hasattr(module, "_OTLPHTTPClient"):
        wrap_function_wrapper(module, "_OTLPHTTPClient.export", wrap_OTLPHTTPClient_export)


def instrument_RequestsHTTPTransport(module):
    if hasattr(module, "RequestsHTTPTransport"):
        wrap_function_wrapper(module, "RequestsHTTPTransport.request", wrap_HTTPTransport_request)


def instrument_Urllib3HTTPTransport(module):
    if hasattr(module, "Urllib3HTTPTransport"):
        wrap_function_wrapper(module, "Urllib3HTTPTransport.request", wrap_HTTPTransport_request)
