# SPDX-License-Identifier: Apache-2.0
"""The GDPdU description standard ("Beschreibungsstandard"): CSV tables described by an
`index.xml` that follows the official DTD `gdpdu-01-09-2004.dtd`.

This is the format a German tax auditor's software (IDEA) reads a data carrier in, when a
business hands its books over for a tax audit (§ 147 Abs. 6 AO, "Datenträgerüberlassung").
A plain helper module (kept out of model discovery by its leading underscore): it knows the
file format and nothing about the books.

What the DTD fixes and this module follows:

- `Table` children in DTD order: URL, Name, Description, Validity, the code page (`UTF8`),
  DecimalSymbol + DigitGroupingSymbol, Range, then VariableLength.
- `VariableLength`: ColumnDelimiter, RecordDelimiter, TextEncapsulator, then EVERY primary
  key before ANY column, then the foreign keys. The CSV columns are read in that declared
  order, so each file is written in it too.
- A foreign key names the TABLE it references (its `Name`, not its URL) and is matched on
  that table's primary key; a column named differently from the key it points at carries an
  `Alias`.
- Numbers with a decimal comma and no digit grouping, dates as DD.MM.YYYY, text in double
  quotes (a quote inside doubled), records ended by CR LF. A line break inside a value would
  end the record early for the reader, so it is written as a space.
- Every file starts with one header line naming its columns, for a human reader; `Range`
  `From` 2 tells the reader's software where the data starts.
"""
import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

from lxml import etree

DTD_NAME = "gdpdu-01-09-2004.dtd"
DATE_FORMAT = "DD.MM.YYYY"
COLUMN_DELIMITER = ";"
RECORD_DELIMITER = "\r\n"
TEXT_ENCAPSULATOR = '"'
_LINE_BREAKS = re.compile(r"[\r\n]+")


class Column:
    """One column: `kind` is "numeric" (with `accuracy` decimals), "text" (with an optional
    `max_length`) or "date"."""

    def __init__(self, name, description, kind="text", accuracy=0, max_length=None):
        self.name = name
        self.description = description
        self.kind = kind
        self.accuracy = accuracy
        self.max_length = max_length

    def format(self, value) -> str:
        if value is None or value == "":
            return ""
        if self.kind == "numeric":
            return format_number(value, self.accuracy)
        if self.kind == "date":
            return format_date(value)
        return format_text(value)


def numeric(name, description, accuracy=0):
    return Column(name, description, "numeric", accuracy=accuracy)


def text(name, description, max_length=None):
    return Column(name, description, "text", max_length=max_length)


def day(name, description):
    return Column(name, description, "date")


class ForeignKey:
    """`columns` of this table reference `table`'s primary key. `aliases` maps a column of
    this table to the referenced key column it stands for, when their names differ."""

    def __init__(self, columns, table, aliases=None):
        self.columns = list(columns)
        self.table = table
        self.aliases = dict(aliases or {})


class Table:
    def __init__(self, url, name, description, primary_key, columns, foreign_keys=()):
        self.url = url
        self.name = name
        self.description = description
        self.primary_key = list(primary_key)
        self.columns = list(columns)
        self.foreign_keys = list(foreign_keys)
        self.rows = []

    @property
    def all_columns(self):
        """Primary key first, then the columns — the order the DTD declares them in, and so
        the order of the values in every record."""
        return self.primary_key + self.columns

    def add(self, **values):
        unknown = set(values) - {c.name for c in self.all_columns}
        if unknown:  # a typo here would silently export an empty column
            raise KeyError(f"Unknown columns for {self.name}: {sorted(unknown)}")  # i18n: diagnostic
        self.rows.append(values)

    def csv(self) -> bytes:
        columns = self.all_columns
        lines = [COLUMN_DELIMITER.join(format_text(c.name) for c in columns)]
        for row in self.rows:
            lines.append(COLUMN_DELIMITER.join(c.format(row.get(c.name)) for c in columns))
        return (RECORD_DELIMITER.join(lines) + RECORD_DELIMITER).encode("utf-8")


def format_number(value, accuracy) -> str:
    quantum = Decimal(1).scaleb(-accuracy) if accuracy else Decimal(1)
    number = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    if number == 0:
        number = abs(number)  # never "-0,00"
    return f"{number:f}".replace(".", ",")


def format_date(value) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    return format_text(value)


def format_text(value) -> str:
    if isinstance(value, bool):
        value = "J" if value else "N"
    flat = _LINE_BREAKS.sub(" ", str(value))
    return TEXT_ENCAPSULATOR + flat.replace(TEXT_ENCAPSULATOR, TEXT_ENCAPSULATOR * 2) + TEXT_ENCAPSULATOR


def _el(parent, tag, value=None):
    element = etree.SubElement(parent, tag)
    if value is not None:
        element.text = str(value)
    return element


def _column_element(parent, tag, column):
    node = _el(parent, tag)
    _el(node, "Name", column.name)
    if column.description:
        _el(node, "Description", column.description)
    if column.kind == "numeric":
        number = _el(node, "Numeric")
        if column.accuracy:
            _el(number, "Accuracy", column.accuracy)
    elif column.kind == "date":
        _el(_el(node, "Date"), "Format", DATE_FORMAT)
    else:
        _el(node, "AlphaNumeric")
        if column.max_length:
            _el(node, "MaxLength", column.max_length)


def index_xml(tables, *, supplier_name, supplier_location, supplier_comment, media_name,
              valid_from, valid_to) -> bytes:
    """The `index.xml` describing `tables`, valid for the period `valid_from`–`valid_to`."""
    root = etree.Element("DataSet")
    _el(root, "Version", "1.0")
    supplier = _el(root, "DataSupplier")
    _el(supplier, "Name", supplier_name)
    _el(supplier, "Location", supplier_location)
    _el(supplier, "Comment", supplier_comment)
    media = _el(root, "Media")
    _el(media, "Name", media_name)
    for table in tables:
        node = _el(media, "Table")
        _el(node, "URL", table.url)
        _el(node, "Name", table.name)
        _el(node, "Description", table.description)
        validity = _el(node, "Validity")
        period = _el(validity, "Range")
        _el(period, "From", format_date(valid_from))
        _el(period, "To", format_date(valid_to))
        _el(validity, "Format", DATE_FORMAT)
        _el(node, "UTF8")
        _el(node, "DecimalSymbol", ",")
        _el(node, "DigitGroupingSymbol", ".")
        _el(_el(node, "Range"), "From", 2)  # the first line names the columns
        layout = _el(node, "VariableLength")
        _el(layout, "ColumnDelimiter", COLUMN_DELIMITER)
        _el(layout, "RecordDelimiter", RECORD_DELIMITER)
        _el(layout, "TextEncapsulator", TEXT_ENCAPSULATOR)
        for column in table.primary_key:
            _column_element(layout, "VariablePrimaryKey", column)
        for column in table.columns:
            _column_element(layout, "VariableColumn", column)
        for key in table.foreign_keys:
            fk = _el(layout, "ForeignKey")
            for column in key.columns:
                _el(fk, "Name", column)
            _el(fk, "References", key.table)
            for source, target in key.aliases.items():
                alias = _el(fk, "Alias")
                _el(alias, "From", source)
                _el(alias, "To", target)
    return etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", pretty_print=True,
        doctype=f'<!DOCTYPE DataSet SYSTEM "{DTD_NAME}">',
    )
