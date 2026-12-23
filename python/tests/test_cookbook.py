"""Answer every cookbook entry through the view, from the fixture publications (OCPCRT-1042).

The entries, their answers and the publications come from orgdata-contract, so this reader, the
GraphQL service and the producer are held to the same questions and bytes.
"""

import pytest
from orgdata_contract.cookbook import (
    Answer,
    Entry,
    SnippetError,
    compare,
    compare_error,
    has_publication,
    load_entries,
    publication_dir,
    run_python,
    select,
)

from orgdatacore.view import View

VARIANT = "full"

CASES = [
    pytest.param(
        entry,
        answer,
        id=f"{entry.id}-{answer.revision}"
        + (f"-{answer.evaluated_at}" if answer.evaluated_at else ""),
        marks=()
        if has_publication(entry.publication, answer.revision, VARIANT)
        else (
            pytest.mark.skip(
                reason=f"no fixture publication for {entry.publication} yet"
            ),
        ),
    )
    for entry in load_entries().values()
    for answer in entry.answers
]


@pytest.mark.parametrize(("entry", "answer"), CASES)
def test_cookbook_entry(entry: Entry, answer: Answer) -> None:
    directory = publication_dir(entry.publication, answer.revision, VARIANT)
    view = View.open(directory, evaluation_time=answer.evaluation_time)
    try:
        result = run_python(entry.python, view, answer.evaluation_time)
    except SnippetError as error:
        assert compare_error(answer, error) is None
        return
    assert compare(answer, select(result, entry.python.select)) is None
