"""Hand-written statement lines in the shapes real statements showed, with literal values.

Nothing here uses the generator, so a misreading of the layout that both the generator and
the parser share would still show."""

from datetime import date

import pytest

from app.ics import parse_statement

LABEL_TO_OWED = (
    "Vorig tegoed Totaal ontvangen betalingen Totaal nieuwe uitgaven Nieuw openstaand saldo"
)
LABEL_OWED_TO_OWED = (
    "Vorig openstaand saldo Totaal ontvangen betalingen Totaal nieuwe uitgaven "
    "Nieuw openstaand saldo"
)

MARCH = [
    "Overzicht van uw creditcard",  # 1
    "Postbus 1 - 1234 AB Stad (Tel: 088) bij incasso:",  # 2
    "Datum Klant-nummer Volgnummer Pagina",  # 3
    "15 maart 2028 12345678901 3 1 van 1",  # 4
    LABEL_OWED_TO_OWED,  # 5
    "€ 100,00 Af € 1.110,00 Bij € 1.425,71 Af € 415,71 Af",  # 6
    "Datum Datum Omschrijving Bedrag Munt Bedrag",  # 7
    "02 mrt. 03 mrt. IDEAL BETALING, DANK U 100,00 Bij",  # 8
    "28 feb. 01 mrt. GEINCASSEERD VORIG SALDO 1.000,00 Bij",  # 9
    "Uw Card met als laatste vier cijfers 1234",  # 10
    "Mw. T. Testpersoon",  # 11
    "10 mrt. 11 mrt. ALBERT HEIJN 1234 AMSTERDAM 25,40 Af",  # 12
    "12 mrt 12 mrt Café de Jaren Amsterdam 12,10 Af",  # 13
    "05 mrt. 06 mrt. AIRBNB * HM8A2B3 LUXEMBOURG 100,00 USD 92,59 Af",  # 14
    "Wisselkoers USD 1,0800",  # 15
    "13 mrt. 14 mrt. Bol.com Utrecht 1.234,56 Af",  # 16
    "Uw Card met als laatste vier cijfers 5678",  # 17
    "Mw. T. Testpersoon",  # 18
    "29 feb. 01 mrt. Hotel Alpenblick Zürich 50,00 CHF 51,07 Af",  # 19
    "Wisselkoers CHF 0,9790",  # 20
    "08 mrt. 09 mrt. HEMA Rotterdam 10,00 Bij",  # 21
    "02 mrt. 03 mrt. Spotify Stockholm 9,99 Af",  # 22
    "Bestedingslimiet Minimaal te betalen bedrag",  # 23
    "€ 3.000,00 € 25,00",  # 24
    "Uw openstaand bedrag € 415,71 wordt rond 28 maart 2028 geïncasseerd.",  # 25
]


def test_a_statement_with_every_line_shape() -> None:
    statement = parse_statement(MARCH)

    assert statement.statement_date == date(2028, 3, 15)
    assert statement.volgnummer == 3
    assert statement.cards == ("1234", "5678")
    assert statement.previous_balance_cents == -10_000
    assert statement.payments_cents == 111_000
    assert statement.spending_cents == 142_571
    assert statement.new_balance_cents == -41_571
    assert [
        (
            row.line_no,
            row.card_identifier,
            row.transacted_on,
            row.booked_on,
            row.amount_cents,
            row.description,
        )
        for row in statement.rows
    ] == [
        (8, None, date(2028, 3, 2), date(2028, 3, 3), 10_000, "IDEAL BETALING, DANK U"),
        (9, None, date(2028, 2, 28), date(2028, 3, 1), 100_000, "GEINCASSEERD VORIG SALDO"),
        (
            12,
            "1234",
            date(2028, 3, 10),
            date(2028, 3, 11),
            -2_540,
            "ALBERT HEIJN 1234 AMSTERDAM",
        ),
        (13, "1234", date(2028, 3, 12), date(2028, 3, 12), -1_210, "Café de Jaren Amsterdam"),
        (
            14,
            "1234",
            date(2028, 3, 5),
            date(2028, 3, 6),
            -9_259,
            "AIRBNB * HM8A2B3 LUXEMBOURG",
        ),
        (16, "1234", date(2028, 3, 13), date(2028, 3, 14), -123_456, "Bol.com Utrecht"),
        (
            19,
            "5678",
            date(2028, 2, 29),
            date(2028, 3, 1),
            -5_107,
            "Hotel Alpenblick Zürich",
        ),
        (21, "5678", date(2028, 3, 8), date(2028, 3, 9), 1_000, "HEMA Rotterdam"),
        (22, "5678", date(2028, 3, 2), date(2028, 3, 3), -999, "Spotify Stockholm"),
    ]
    assert all(row.raw_description == row.description for row in statement.rows)
    assert all(row.occurrence == 0 for row in statement.rows)
    assert all(row.balance_before_cents is None for row in statement.rows)
    assert all(row.balance_after_cents is None for row in statement.rows)


JANUARY = [
    "Datum Klant-nummer Volgnummer Pagina",  # 1
    "10 januari 2027 12345678901 12 1 van 2",  # 2
    "Vorig tegoed Totaal ontvangen betalingen Totaal nieuwe uitgaven Nieuw tegoed",  # 3
    "€ 20,00 Bij € 0,00 € 15,00 Af € 5,00 Bij",  # 4
    "Datum Datum Omschrijving Bedrag Munt Bedrag",  # 5
    "Uw Card met als laatste vier cijfers 1111",  # 6
    "Mw. T. Testpersoon",  # 7
    "28 dec. 29 dec. Bol.com Utrecht 10,00 Af",  # 8
    "Bestedingslimiet Minimaal te betalen bedrag",  # 9
    "€ 3.000,00 € 25,00",  # 10
    "Datum Klant-nummer Volgnummer Pagina",  # 11
    "10 januari 2027 12345678901 12 2 van 2",  # 12
    "Vorig tegoed Totaal ontvangen betalingen Totaal nieuwe uitgaven Nieuw tegoed",  # 13
    "€ 20,00 Bij € 0,00 € 15,00 Af € 5,00 Bij",  # 14
    "Datum Datum Omschrijving Bedrag Munt Bedrag",  # 15
    "02 jan. 03 jan. HEMA Rotterdam 5,00 Af",  # 16
]


def test_a_december_purchase_on_a_january_statement_and_a_card_across_a_page_break() -> None:
    statement = parse_statement(JANUARY)

    assert statement.statement_date == date(2027, 1, 10)
    assert statement.cards == ("1111",)
    assert (
        statement.previous_balance_cents,
        statement.payments_cents,
        statement.spending_cents,
        statement.new_balance_cents,
    ) == (2_000, 0, 1_500, 500)
    assert [
        (row.line_no, row.card_identifier, row.transacted_on, row.booked_on, row.amount_cents)
        for row in statement.rows
    ] == [
        (8, "1111", date(2026, 12, 28), date(2026, 12, 29), -1_000),
        (16, "1111", date(2027, 1, 2), date(2027, 1, 3), -500),
    ]


def test_a_bare_zero_summary_with_no_rows() -> None:
    statement = parse_statement(
        [
            "Datum Klant-nummer Volgnummer Pagina",
            "01 februari 2026 12345678901 1 1 van 1",
            "Vorig tegoed Totaal ontvangen betalingen Totaal nieuwe uitgaven Nieuw tegoed",
            "€ 0,00 € 0,00 € 0,00 € 0,00",
        ]
    )

    assert statement.rows == ()
    assert statement.cards == ()
    assert statement.new_balance_cents == 0


def test_a_description_that_looks_like_a_card_header_stays_a_description() -> None:
    statement = parse_statement(
        [
            "Datum Klant-nummer Volgnummer Pagina",
            "01 februari 2026 12345678901 1 1 van 1",
            LABEL_TO_OWED,
            "€ 0,00 € 0,00 € 4,00 Af € 4,00 Af",
            "Uw Card met als laatste vier cijfers 9999",
            "30 jan. 31 jan. Uw Card met als laatste vier cijfers 4,00 Af",
        ]
    )

    assert [row.description for row in statement.rows] == ["Uw Card met als laatste vier cijfers"]


@pytest.mark.parametrize(
    ("line", "booked"),
    [
        ("03 mei 04 mei Webshop 1,00 Af", date(2026, 5, 4)),
        ("03 mrt. 04 mrt. Webshop 1,00 Af", date(2026, 3, 4)),
        ("03 maa. 04 maa. Webshop 1,00 Af", date(2026, 3, 4)),
        ("03 okt. 04 okt. Webshop 1,00 Af", date(2025, 10, 4)),
    ],
)
def test_month_spellings(line: str, booked: date) -> None:
    statement = parse_statement(
        [
            "Datum Klant-nummer Volgnummer Pagina",
            "20 mei 2026 12345678901 1 1 van 1",
            LABEL_TO_OWED,
            "€ 0,00 € 0,00 € 1,00 Af € 1,00 Af",
            line,
        ]
    )

    assert statement.rows[0].booked_on == booked


def _one_row_statement(statement: str, row: str) -> list[str]:
    return [
        "Datum Klant-nummer Volgnummer Pagina",
        statement,
        LABEL_TO_OWED,
        "\u20ac 0,00 \u20ac 0,00 \u20ac 1,00 Af \u20ac 1,00 Af",
        row,
    ]


def test_a_purchase_a_year_before_its_booking_gets_the_earlier_year() -> None:
    # The purchase is after the booking in (month, day), so it fell in the year before.
    statement = parse_statement(
        _one_row_statement("10 maart 2025 12345678901 1 1 van 1", "25 mrt. 03 mrt. Webshop 1,00 Af")
    )

    assert statement.rows[0].transacted_on == date(2024, 3, 25)
    assert statement.rows[0].booked_on == date(2025, 3, 3)


def test_a_december_purchase_booked_in_january_on_a_january_statement() -> None:
    statement = parse_statement(
        _one_row_statement(
            "10 januari 2027 12345678901 1 1 van 1", "30 dec. 02 jan. Webshop 1,00 Af"
        )
    )

    assert statement.rows[0].transacted_on == date(2026, 12, 30)
    assert statement.rows[0].booked_on == date(2027, 1, 2)


def test_29_february_booked_in_march_of_a_leap_year() -> None:
    statement = parse_statement(
        _one_row_statement("10 maart 2028 12345678901 1 1 van 1", "29 feb. 01 mrt. Webshop 1,00 Af")
    )

    assert statement.rows[0].transacted_on == date(2028, 2, 29)
    assert statement.rows[0].booked_on == date(2028, 3, 1)


REPEATED = [
    "Datum Klant-nummer Volgnummer Pagina",  # 1
    "10 februari 2027 12345678901 4 1 van 2",  # 2
    LABEL_TO_OWED,  # 3
    "\u20ac 0,00 \u20ac 0,00 \u20ac 18,00 Af \u20ac 18,00 Af",  # 4
    "Datum Datum Omschrijving Bedrag Munt Bedrag",  # 5
    "Uw Card met als laatste vier cijfers 1111",  # 6
    "Mw. T. Testpersoon",  # 7
    "02 feb. 03 feb. Bol.com Utrecht 10,00 Af",  # 8
    "Uw Card met als laatste vier cijfers 2222",  # 9
    "Mw. T. Testpersoon",  # 10
    "04 feb. 05 feb. HEMA Rotterdam 5,00 Af",  # 11
    "Bestedingslimiet Minimaal te betalen bedrag",  # 12
    "\u20ac 3.000,00 \u20ac 25,00",  # 13
    "Datum Klant-nummer Volgnummer Pagina",  # 14
    "10 februari 2027 12345678901 4 2 van 2",  # 15
    LABEL_TO_OWED,  # 16
    "\u20ac 0,00 \u20ac 0,00 \u20ac 18,00 Af \u20ac 18,00 Af",  # 17
    "Datum Datum Omschrijving Bedrag Munt Bedrag",  # 18
    "Uw Card met als laatste vier cijfers 1111",  # 19
    "Mw. T. Testpersoon",  # 20
    "06 feb. 07 feb. Spotify Stockholm 3,00 Af",  # 21
]


def test_a_card_header_repeated_on_a_later_page_re_enters_that_card() -> None:
    statement = parse_statement(REPEATED)

    assert statement.cards == ("1111", "2222")
    assert [(row.line_no, row.card_identifier, row.amount_cents) for row in statement.rows] == [
        (8, "1111", -1_000),
        (11, "2222", -500),
        (21, "1111", -300),
    ]
