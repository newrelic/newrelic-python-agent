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

"""
This script is used to automatically add new vectorstore classes to the newrelic-python-agent.
To run this script, start from the root of the newrelic-python-agent repository and run:
    `python tests/mlmodel_langchain/new_vectorstore_adder.py [extra_package ...]`
This will generate the necessary code to instrument the new vectorstore classes in the local
copy of the newrelic-python-agent repository.

Vectorstore classes are discovered by importing every installed `langchain*` package and collecting
all subclasses of `langchain_core.vectorstores.VectorStore`. Run this from an environment with the
desired integration packages installed (e.g. the mlmodel_langchain tox env). Any packages that do
not start with `langchain` can be scanned as well by passing their names as arguments.
"""

import importlib
import importlib.metadata
import inspect
import pkgutil
import sys
from pathlib import Path
from textwrap import dedent

try:
    from langchain_core.vectorstores import VectorStore
except ImportError:
    sys.exit(
        "langchain_core is not installed in this Python environment. Run this script with an interpreter that has "
        "the LangChain integration packages installed, e.g. the mlmodel_langchain tox env:\n"
        "    .tox/python-mlmodel_langchain-py313/bin/python tests/mlmodel_langchain/new_vectorstore_adder.py"
    )

from newrelic.hooks.mlmodel_langchain import VECTORSTORE_CLASSES

REPO_PATH = Path(__file__).resolve().parent.parent.parent


def import_package_tree(package_name):
    """Import a package and all of its submodules, ignoring modules that fail due to missing optional deps."""
    try:
        package = importlib.import_module(package_name)
    except Exception:
        return

    for module_info in pkgutil.walk_packages(getattr(package, "__path__", []), prefix=f"{package_name}."):
        try:
            importlib.import_module(module_info.name)
        except Exception:
            continue


def find_vectorstore_classes(extra_packages=()):
    """
    Return a {class_name: module_path} mapping of all concrete VectorStore subclasses that were found.
    
    The `extra_packages` argument is to account for a scenario where New Relic may want to instrument
    VectorStore subclasses from packages that do not start with `langchain`.  An example of this is
    Databricks' databricks-langchain package, which provides DatabricksVectorSearch.  To run this:
        `python tests/mlmodel_langchain/new_vectorstore_adder.py databricks_langchain`
    """
    package_names = set(extra_packages)
    for dist in importlib.metadata.distributions():
        name = (dist.metadata["Name"] or "").lower().replace("-", "_")
        if ("langchain" in name) and (name != "langchain_core"):
            package_names.add(name)

    for package_name in sorted(package_names):
        import_package_tree(package_name)

    classes = {}
    pending = list(VectorStore.__subclasses__())
    while pending:
        class_ = pending.pop()
        pending.extend(class_.__subclasses__())
        if not inspect.isabstract(class_):
            classes[class_.__name__] = class_

    return classes


def add_to_config(directory, instrumented_class=None):
    # Only implement this if there is not an instrumented class within the directory already.
    if instrumented_class:
        return

    config_path = REPO_PATH / "newrelic" / "config.py"
    with config_path.open("r+") as file:
        text = file.read()
        text = text.replace(
            "VectorStores with similarity_search method",
            dedent(
                f"""
                    VectorStores with similarity_search method
                        _process_module_definition(
                            "{directory}",
                            "newrelic.hooks.mlmodel_langchain",
                            "instrument_langchain_vectorstore_similarity_search",
                        )
                """.lstrip("\n")
            ),
            1,
        )
        file.seek(0)
        file.write(text)


def add_to_hooks(class_name, directory, instrumented_class=None):
    langchain_path = REPO_PATH / "newrelic" / "hooks" / "mlmodel_langchain.py"
    with langchain_path.open("r+") as file:
        text = file.read()

        # The directory does not exist yet.  Add the new directory and class name to the beginning of the dictionary
        if not instrumented_class:
            text = text.replace(
                "VECTORSTORE_CLASSES = {", "VECTORSTORE_CLASSES = {\n    " + f'"{directory}": "{class_name}",', 1
            )

        # The directory exists, and there are multiple instrumented classes in it.  Append to the list.
        elif isinstance(instrumented_class, list):
            original_list = str(instrumented_class).replace("'", '"')
            instrumented_class.append(class_name)
            instrumented_class = str(instrumented_class).replace("'", '"')
            text = text.replace(
                f'"{directory}": {original_list}',
                f'"{directory}": {instrumented_class}',
            )

        # The directory exists, but it only has one class.  We need to convert this to a list.
        else:
            text = text.replace(f'"{instrumented_class}"', f'["{instrumented_class}", "{class_name}"]', 1)

        file.seek(0)
        file.write(text)


def instrumented_directory(module_path):
    """Collapse a defining submodule (vectorstores.redis.base) to its public package (vectorstores.redis)."""
    head, sep, tail = module_path.partition("vectorstores.")
    return f"{head}{sep}{tail.split('.')[0]}" if sep else module_path


def main():
    _test_vectorstore_modules_instrumented_ignored_classes = {
        "VectorStore",  # Base class
        "Zilliz",  # Inherited from Milvus, which we are already instrumenting.
    }

    already_instrumented_names = set()
    for value in VECTORSTORE_CLASSES.values():
        already_instrumented_names.update(value if isinstance(value, list) else [value])

    added = []
    for class_name, class_ in sorted(find_vectorstore_classes(sys.argv[1:]).items()):
        directory = instrumented_directory(class_.__module__)
        instrumented_class = VECTORSTORE_CLASSES.get(directory, None)

        if (
            not hasattr(class_, "similarity_search")
            or class_name in _test_vectorstore_modules_instrumented_ignored_classes
        ):
            continue

        # Because the langchain_community repo has been sunset, some of these
        # instruments are being maintained in langchain_core, and some elsewhere.
        # Beucase of this, it is no longer enough to check the instrumented name;
        # we must also check the directory it belongs to.
        if (class_name in already_instrumented_names) and (directory in VECTORSTORE_CLASSES):
            continue

        # Add in newrelic/config.py if there is not an instrumented directory
        # Otherwise, config already exists, so no need to duplicate it.
        add_to_config(directory, instrumented_class)

        # Add in newrelic/hooks/mlmodel_langchain.py
        add_to_hooks(class_name, directory, instrumented_class)
        added.append(f"{directory}.{class_name}")

    if added:
        print("Added instrumentation for:")
        for name in added:
            print(f"    {name}")
    else:
        print("All discovered vectorstore classes are already instrumented.")


if __name__ == "__main__":
    main()
