"""The checkbox answers of the attendees, as columns of an Excel export (#2085).

Staff exports only. An OAuth app token must not reach the file.
"""

import itertools
import typing as t
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from openpyxl import Workbook
from openpyxl.styles import Alignment

from events.models import CheckboxAcceptance, EventRSVP, Ticket
from events.models.checkbox import CheckboxAnswer
from events.service.checkbox_service import answers_for_ticket
from events.utils.checkboxes import checkbox_id

from .formatting import auto_fit_columns, sanitize_cell, style_header_row

_BATCH_SIZE = 100  # one series pass can store megabytes of texts

_NOTES: tuple[str, ...] = (
    "The answers are those of the buyer of the ticket, or of the person who said yes to the event.",
    "A ticket shows the answers of the buyer also when it has the name of another person. "
    "That other person did not answer.",
    'Exception: on a group ticket only one row of the group has the answers. The other rows have "No answer", '
    "also when they show the name and email of the buyer.",
    "Accepted: the buyer (or the person who said yes) ticked the checkbox.",
    "Not accepted: the checkbox is optional, and they did not tick it.",
    "No answer: this checkbox was not asked for this ticket or RSVP. For example, it belongs to another ticket tier, "
    "staff issued the ticket, or the checkbox was added or changed later.",
    "No answer can also mean that the checkbox is optional and the answers did not include it.",
    "A changed text gets a new column.",
)

type ColumnKey = tuple[t.Literal["event", "tier"], UUID]
type RowAnswers = dict[ColumnKey, bool]


@dataclass(frozen=True)
class CheckboxColumn:
    """One checkbox: its scope and one text.

    Attributes:
        key: The scope and the id of the text.
        text: The text that was shown.
        tier_names: The names of the tiers that showed it, sorted. Empty for event scope.
    """

    key: ColumnKey
    text: str
    tier_names: list[str]


@dataclass(frozen=True)
class CheckboxColumns:
    """The columns, and the answers of each row.

    Attributes:
        columns: Event scope first, then tier scope. Inside each, the oldest first.
        ticket_rows: One entry for each ticket, in the order of the given list.
        rsvp_rows: One entry for each RSVP, in the order of the given list.
    """

    columns: list[CheckboxColumn]
    ticket_rows: list[RowAnswers]
    rsvp_rows: list[RowAnswers]

    @property
    def headings(self) -> list[str]:
        """The headings of the columns."""
        return [f"Checkbox {number}" for number in range(1, len(self.columns) + 1)]

    def cells(self, row: RowAnswers) -> list[str]:
        """The cells of one attendee row, one for each column."""
        labels = {True: "Accepted", False: "Not accepted", None: "No answer"}
        return [labels[row.get(column.key)] for column in self.columns]


class _Collector:
    """Gathers the columns while the answers are read. It keeps each text once."""

    def __init__(self) -> None:
        self.texts: dict[ColumnKey, str] = {}
        self.tier_names: defaultdict[ColumnKey, set[str]] = defaultdict(set)
        self.first_seen: dict[ColumnKey, tuple[datetime, int]] = {}

    def read(self, stored: list[CheckboxAnswer], shown: list[CheckboxAnswer], answered_at: datetime) -> RowAnswers:
        """Register the ``shown`` entries of the ``stored`` list and return the answers of the row."""
        row: RowAnswers = {}
        for position, answer in enumerate(stored):
            if answer not in shown:
                continue
            key: ColumnKey = (answer["scope"], checkbox_id(answer["text"]))
            self.texts.setdefault(key, answer["text"])
            if answer["scope"] == "tier":
                self.tier_names[key].add(answer["tier_name"])
            seen = (answered_at, position)
            self.first_seen[key] = min(seen, self.first_seen.get(key, seen))
            row[key] = answer["accepted"]
        return row

    def columns(self) -> list[CheckboxColumn]:
        """The columns in their final order."""
        keys = sorted(self.texts, key=lambda key: (key[0] != "event", self.first_seen[key], key[1]))
        return [CheckboxColumn(key, self.texts[key], sorted(self.tier_names.get(key, ()))) for key in keys]


def load_checkbox_columns(tickets: list[Ticket], rsvps: list[EventRSVP]) -> CheckboxColumns:
    """Read the checkbox answers of the exported tickets and RSVPs.

    The acceptances are not joined to the tickets: their JSON can be large and would repeat for each ticket.

    Args:
        tickets: The exported tickets. A group companion gets no answers: the lead has them.
        rsvps: The exported RSVPs. Each one gets its newest answers.

    Returns:
        The columns and the answers of each row. One query for each batch of acceptances or RSVPs.
    """
    collector = _Collector()

    ticket_rows: list[RowAnswers] = [{} for _ in tickets]
    wanted: defaultdict[UUID, list[int]] = defaultdict(list)
    for index, ticket in enumerate(tickets):
        if ticket.checkbox_acceptance_id and not ticket.is_group_companion:
            wanted[ticket.checkbox_acceptance_id].append(index)
    for ids in itertools.batched(wanted, _BATCH_SIZE):
        acceptances = CheckboxAcceptance.objects.filter(pk__in=ids)
        for pk, answers, answered_at in acceptances.values_list("pk", "answers", "answered_at"):
            for index in wanted[pk]:
                ticket = tickets[index]
                shown = answers_for_ticket(answers, ticket.event_id, ticket.tier_id)
                ticket_rows[index] = collector.read(answers, shown, answered_at)

    rsvp_rows: list[RowAnswers] = [{} for _ in rsvps]
    positions = {rsvp.pk: index for index, rsvp in enumerate(rsvps)}
    for ids in itertools.batched(positions, _BATCH_SIZE):
        newest = (
            CheckboxAcceptance.objects.filter(rsvp_id__in=ids)
            .order_by("rsvp_id", "-answered_at", "-created_at")
            .distinct("rsvp_id")
        )
        for rsvp_id, answers, answered_at in newest.values_list("rsvp_id", "answers", "answered_at"):
            rsvp_rows[positions[rsvp_id]] = collector.read(answers, answers, answered_at)

    return CheckboxColumns(collector.columns(), ticket_rows, rsvp_rows)


def write_checkboxes_sheet(wb: Workbook, checkboxes: CheckboxColumns) -> None:
    """Add the sheet that gives the text of each checkbox column. No sheet when there is no column."""
    if not checkboxes.columns:
        return
    ws = wb.create_sheet("Checkboxes")
    ws.append(["Checkbox", "Shown for", "Text"])
    for heading, column in zip(checkboxes.headings, checkboxes.columns, strict=True):
        scope, _ = column.key
        shown_for = "Event" if scope == "event" else f"Ticket tier: {', '.join(column.tier_names)}"
        ws.append([heading, sanitize_cell(shown_for), sanitize_cell(column.text)])

    # Before the notes: the filter covers only the table, and the notes do not widen column A.
    style_header_row(ws)
    auto_fit_columns(ws)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    ws.append([])
    for note in _NOTES:
        ws.append([note])
