import calendar
import csv
import io
import math
import os
import re
import smtplib
import unicodedata
from datetime import date, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, current_app, flash, redirect, render_template, request, url_for
from reportlab.lib.pagesizes import landscape, legal
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError
from auth import register_auth
from models import AUDIT_ACTOR, ChangeLog, FlightLog, HOUR_FIELD_LABELS, HOUR_FIELDS, Pilot, TypeRating, db, utcnow


DOTENV_PATH = Path(__file__).resolve().with_name('.env')


CSV_COLUMNS = (
    'Date', 'Type', 'Registration', 'Departure', 'Arrival', '1st_Pilot', '2nd_Pilot',
    'Single_Day_Dual', 'Single_Day_PIC', 'Single_Day_Co_Pilot',
    'Single_Night_Dual', 'Single_Night_PIC', 'Single_Night_Co_Pilot',
    'Multi_Day_Dual', 'Multi_Day_PIC', 'Multi_Day_Co_Pilot',
    'Multi_Night_Dual', 'Multi_Night_PIC', 'Multi_Night_Co_Pilot',
    'Seaplane', 'Cross_Country', 'IFR', 'Hood', 'Simulator', 'PIC_Under_Supervision',
    'Crew_Role', 'Day_Takeoffs', 'Day_Landings', 'Night_Takeoffs', 'Night_Landings',
    'Instrument_Approaches', 'Remarks',
)

COUNT_FIELDS = {
    'day_takeoffs': 'Day_Takeoffs', 'day_landings': 'Day_Landings',
    'night_takeoffs': 'Night_Takeoffs', 'night_landings': 'Night_Landings',
    'instrument_approaches': 'Instrument_Approaches',
}
PER_PAGE_OPTIONS = (10, 20, 50, 100)
DEFAULT_PER_PAGE = 20
LOGBOOK_FILTER_FIELDS = ('aircraft_type', 'registration', 'departure', 'arrival')
PDF_PAGE_SIZE = landscape(legal)
PDF_MARGIN = 28
PDF_TABLE_COLUMNS = (
    ('Date', 48), ('Aircraft Type', 62), ('Registration', 50), ('Departure', 43), ('Arrival', 43),
    ('Day Dual', 42), ('Day PIC', 42), ('Day Co-Pilot', 45),
    ('Night Dual', 42), ('Night PIC', 42), ('Night Co-Pilot', 45), ('PIC U/S', 47),
    ('Seaplane / Float', 42), ('Cross Country', 42), ('IFR', 35), ('Hood', 38),
    ('Simulator', 35), ('Total', 43), ('Remarks', 166),
)
PDF_TOTAL_FIELDS = (
    ('day_dual', 'D-Dual'), ('day_pic', 'D-PIC'), ('day_co_pilot', 'D-CoP'),
    ('night_dual', 'N-Dual'), ('night_pic', 'N-PIC'), ('night_co_pilot', 'N-CoP'),
    ('pic_us', 'PIC U/S'), ('seaplane', 'Float'), ('cross_country', 'XC'), ('ifr', 'IFR'),
    ('hood', 'Hood'), ('simulator', 'Sim'), ('total_time', 'Total'),
)
PDF_TABLE_HEADER_TOP = 506
PDF_TABLE_HEADER_HEIGHT = 30
PDF_TABLE_BODY_BOTTOM = 96
PDF_BODY_HEIGHT = PDF_TABLE_HEADER_TOP - PDF_TABLE_HEADER_HEIGHT - PDF_TABLE_BODY_BOTTOM
PDF_ROW_FONT_SIZE = 5.8
PDF_ROW_LINE_HEIGHT = 7
PDF_MAX_CELL_LINES = 3
LEGACY_CSV_ALIASES = {
    'Single_Day_PIC': ('Single_Day_Pilot_Flying',),
    'Single_Day_Co_Pilot': ('Singel_Day_Pilot_Monitory', 'Single_Day_Pilot_Monitory'),
    'Single_Night_PIC': ('Single_Night_Pilot_Flying',),
    'Single_Night_Co_Pilot': ('Single_Night_Pilot_Monitory',),
    'Multi_Day_PIC': ('Multi_Day_Pilot_Flying',),
    'Multi_Day_Co_Pilot': ('Multi_Day_Pilot_Monitory',),
    'Multi_Night_PIC': ('Multi_Night_Pilot_Flying',),
    'Multi_Night_Co_Pilot': ('Multi_Night_Pilot_Monitory',),
}


def parse_flight_date(value):
    """Return a date from an ISO value or a spreadsheet value such as 1985 07 11 or 1985/07/11."""
    if isinstance(value, date):
        return value
    raw_value = str(value or '').strip()
    if not raw_value:
        return None
    try:
        return date.fromisoformat(raw_value)
    except ValueError:
        pass
    parts = re.fullmatch(r'(\d{4})[\s./-](\d{1,2})[\s./-](\d{1,2})', raw_value)
    if not parts:
        return None
    year, month, day = (int(part) for part in parts.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_hours(value):
    """Return a non-negative hour value, treating an empty input as zero."""
    raw_value = str(value or '').strip()
    if not raw_value:
        return 0.0
    if ',' in raw_value and '.' not in raw_value:
        raw_value = raw_value.replace(',', '.')
    try:
        hours = Decimal(raw_value)
    except InvalidOperation as error:
        raise ValueError('Enter a valid non-negative number of hours.') from error
    if not hours.is_finite() or hours < 0:
        raise ValueError('Enter a valid non-negative number of hours.')
    number = float(hours)
    if not math.isfinite(number):
        raise ValueError('Enter a valid non-negative number of hours.')
    return 0.0 if number == 0 else number


def parse_count(value):
    raw_value = str(value or '').strip()
    if not raw_value:
        return 0
    if not re.fullmatch(r'\d+', raw_value):
        raise ValueError('Enter a non-negative whole number.')
    return int(raw_value)


def parse_per_page(value):
    raw_value = str(value or '').strip().casefold()
    if raw_value == 'all':
        return None
    try:
        per_page = int(raw_value)
    except ValueError:
        return DEFAULT_PER_PAGE
    return per_page if 1 <= per_page <= 500 else DEFAULT_PER_PAGE


def parse_page(value):
    try:
        page = int(str(value or '').strip())
    except ValueError:
        return 1
    return page if page >= 1 else 1


def build_logbook_filters(args):
    return {
        field: str(args.get(field, '') or '').strip()
        for field in LOGBOOK_FILTER_FIELDS
    }


def _pdf_cell_lines(value, width):
    text_value = _pdf_safe_text(value)
    return simpleSplit(text_value, 'Helvetica', PDF_ROW_FONT_SIZE, width - 6)[:PDF_MAX_CELL_LINES] or ['']


def _pdf_safe_text(value):
    return unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'replace').decode('ascii')


def _pdf_row_values(flight):
    return (
        flight.flight_date.isoformat(), flight.aircraft_type, flight.registration, flight.departure, flight.arrival,
        f'{flight.day_dual:.1f}', f'{flight.day_pic:.1f}', f'{flight.day_co_pilot:.1f}',
        f'{flight.night_dual:.1f}', f'{flight.night_pic:.1f}', f'{flight.night_co_pilot:.1f}',
        f'{flight.pic_us:.1f}', f'{flight.seaplane:.1f}', f'{flight.cross_country:.1f}', f'{flight.ifr:.1f}',
        f'{flight.hood:.1f}', f'{flight.simulator:.1f}', f'{flight.total_time:.1f}', flight.remarks,
    )


def _pdf_row_height(flight):
    values = _pdf_row_values(flight)
    type_lines = _pdf_cell_lines(values[1], PDF_TABLE_COLUMNS[1][1])
    remarks_lines = _pdf_cell_lines(values[-1], PDF_TABLE_COLUMNS[-1][1])
    line_count = min(PDF_MAX_CELL_LINES, max(len(type_lines), len(remarks_lines)))
    return max(20, line_count * PDF_ROW_LINE_HEIGHT + 8)


def _pdf_flight_totals(flights):
    totals = {key: 0.0 for key, _ in PDF_TOTAL_FIELDS}
    for flight in flights:
        for key, _ in PDF_TOTAL_FIELDS:
            totals[key] += flight.total_time if key == 'total_time' else getattr(flight, key)
    return totals


def build_pdf_pages(flights):
    pages = []
    current_flights, current_heights, current_height = [], [], 0
    for flight in flights:
        row_height = _pdf_row_height(flight)
        if current_flights and current_height + row_height > PDF_BODY_HEIGHT:
            pages.append((current_flights, current_heights))
            current_flights, current_heights, current_height = [], [], 0
        current_flights.append(flight)
        current_heights.append(row_height)
        current_height += row_height
    if current_flights or not pages:
        pages.append((current_flights, current_heights))

    carried_forward = {key: 0.0 for key, _ in PDF_TOTAL_FIELDS}
    result = []
    for page_flights, row_heights in pages:
        brought_forward = carried_forward.copy()
        page_totals = _pdf_flight_totals(page_flights)
        carried_forward = {
            key: brought_forward[key] + page_totals[key]
            for key, _ in PDF_TOTAL_FIELDS
        }
        result.append({
            'flights': page_flights, 'row_heights': row_heights,
            'brought_forward': brought_forward, 'page_totals': page_totals,
            'carried_forward': carried_forward.copy(),
        })
    return result


def _draw_pdf_totals(pdf, y, label, totals):
    width, _ = PDF_PAGE_SIZE
    value_start = PDF_MARGIN + 94
    item_width = (width - PDF_MARGIN - value_start) / len(PDF_TOTAL_FIELDS)
    pdf.setFont('Helvetica-Bold', 6.2)
    pdf.drawString(PDF_MARGIN, y, label)
    pdf.setFont('Helvetica', 5.8)
    for index, (key, short_label) in enumerate(PDF_TOTAL_FIELDS):
        pdf.drawString(value_start + index * item_width, y, f'{short_label} {totals[key]:.1f}')


def _draw_pdf_page(pdf, pilot, page_data, page_number, total_pages):
    width, height = PDF_PAGE_SIZE
    pdf.setFillColorRGB(0.08, 0.12, 0.18)
    pdf.setFont('Helvetica-Bold', 12)
    pdf.drawString(PDF_MARGIN, height - 27, 'TRANSPORT CANADA - PERSONAL PILOT LOGBOOK')
    pdf.setFont('Helvetica', 7)
    pdf.drawRightString(width - PDF_MARGIN, height - 27, f'Page {page_number} of {total_pages}')
    pdf.setFont('Helvetica-Bold', 8)
    pdf.drawString(PDF_MARGIN, height - 43, f'Pilot: {_pdf_safe_text(pilot.full_name) or "Not recorded"}')
    pdf.setFont('Helvetica', 7)
    pdf.drawString(PDF_MARGIN + 300, height - 43, f'Email: {_pdf_safe_text(pilot.email) or "Not recorded"}')
    pdf.drawString(PDF_MARGIN, height - 56, f'Licence number: {_pdf_safe_text(pilot.licence_number) or "Not recorded"}')
    _draw_pdf_totals(pdf, height - 73, 'Brought forward', page_data['brought_forward'])

    table_top = PDF_TABLE_HEADER_TOP
    table_bottom = table_top - PDF_TABLE_HEADER_HEIGHT
    pdf.setFillColorRGB(0.88, 0.90, 0.92)
    pdf.rect(PDF_MARGIN, table_bottom, width - 2 * PDF_MARGIN, PDF_TABLE_HEADER_HEIGHT, fill=1, stroke=0)
    pdf.setFillColorRGB(0.08, 0.12, 0.18)
    pdf.setFont('Helvetica-Bold', 5.8)
    x = PDF_MARGIN
    for label, column_width in PDF_TABLE_COLUMNS:
        header_lines = simpleSplit(label, 'Helvetica-Bold', 5.8, column_width - 4)[:2]
        for line_index, line in enumerate(header_lines):
            pdf.drawCentredString(x + column_width / 2, table_top - 11 - line_index * 7, line)
        x += column_width

    cursor_y = table_bottom
    if not page_data['flights']:
        pdf.setFont('Helvetica-Oblique', 8)
        pdf.drawString(PDF_MARGIN + 8, cursor_y - 15, 'No flight records to display.')
    for row_index, (flight, row_height) in enumerate(zip(page_data['flights'], page_data['row_heights'])):
        row_bottom = cursor_y - row_height
        pdf.setFillColorRGB(0.96, 0.97, 0.98) if row_index % 2 == 0 else pdf.setFillColorRGB(1, 1, 1)
        pdf.rect(PDF_MARGIN, row_bottom, width - 2 * PDF_MARGIN, row_height, fill=1, stroke=0)
        values = _pdf_row_values(flight)
        x = PDF_MARGIN
        pdf.setFillColorRGB(0.08, 0.12, 0.18)
        pdf.setFont('Helvetica', PDF_ROW_FONT_SIZE)
        for column_index, ((_, column_width), value) in enumerate(zip(PDF_TABLE_COLUMNS, values)):
            if column_index in (1, len(PDF_TABLE_COLUMNS) - 1):
                lines = _pdf_cell_lines(value, column_width)
            else:
                lines = [_pdf_safe_text(value)]
            for line_index, line in enumerate(lines):
                pdf.drawString(x + 3, cursor_y - 8 - line_index * PDF_ROW_LINE_HEIGHT, line)
            x += column_width
        pdf.setStrokeColorRGB(0.72, 0.75, 0.78)
        pdf.setLineWidth(0.25)
        pdf.line(PDF_MARGIN, row_bottom, width - PDF_MARGIN, row_bottom)
        cursor_y = row_bottom

    pdf.setStrokeColorRGB(0.55, 0.58, 0.62)
    pdf.setLineWidth(0.35)
    x = PDF_MARGIN
    pdf.line(PDF_MARGIN, table_top, width - PDF_MARGIN, table_top)
    pdf.line(PDF_MARGIN, table_bottom, width - PDF_MARGIN, table_bottom)
    for _, column_width in PDF_TABLE_COLUMNS:
        pdf.line(x, table_top, x, cursor_y)
        x += column_width
    pdf.line(width - PDF_MARGIN, table_top, width - PDF_MARGIN, cursor_y)

    _draw_pdf_totals(pdf, 79, 'Page totals', page_data['page_totals'])
    _draw_pdf_totals(pdf, 64, 'Carried forward', page_data['carried_forward'])
    pdf.setFont('Helvetica-Oblique', 5.8)
    pdf.drawString(
        PDF_MARGIN, 49,
        'PIC U/S is included in Co-Pilot. Float, XC, IFR, Hood and Simulator are tracked separately and excluded from aircraft Total.',
    )
    pdf.setLineWidth(0.7)
    pdf.line(PDF_MARGIN, 29, PDF_MARGIN + 350, 29)
    pdf.setFont('Helvetica', 6.5)
    pdf.drawString(PDF_MARGIN, 17, "Pilot's certification signature")
    pdf.drawString(PDF_MARGIN + 390, 29, 'Date: ____________________')
    pdf.showPage()


def build_logbook_pdf(pilot, flights):
    pages = build_pdf_pages(flights)
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=PDF_PAGE_SIZE, pageCompression=0)
    pdf.setTitle('Transport Canada Pilot Logbook')
    pdf.setAuthor(_pdf_safe_text(pilot.full_name))
    for page_number, page_data in enumerate(pages, start=1):
        _draw_pdf_page(pdf, pilot, page_data, page_number, len(pages))
    pdf.save()
    return output.getvalue()


def validate_flight_data(data):
    values = {}
    errors = []
    flight_date = parse_flight_date(data.get('date', ''))
    if flight_date is None:
        errors.append('A valid flight date is required.')
    else:
        values['flight_date'] = flight_date

    values['aircraft_type'] = str(data.get('aircraft_type', '') or '').strip()
    values['registration'] = str(data.get('registration', '') or '').strip().upper()
    values['departure'] = str(data.get('departure', '') or '').strip().upper()
    values['arrival'] = str(data.get('arrival', '') or '').strip().upper()
    values['first_pilot'] = str(data.get('first_pilot', '') or '').strip()
    values['second_pilot'] = str(data.get('second_pilot', '') or '').strip()
    values['remarks'] = str(data.get('remarks', '') or '').strip()
    raw_role = str(data.get('crew_role', '') or '').strip().upper()
    if raw_role not in ('', 'PF', 'PM', 'SPLIT'):
        errors.append('Crew role must be PF, PM, Split, or blank.')
    values['crew_role'] = 'Split' if raw_role == 'SPLIT' else raw_role
    for field in HOUR_FIELDS:
        try:
            values[field] = parse_hours(data.get(field, ''))
        except ValueError:
            errors.append(f'{HOUR_FIELD_LABELS[field]} must be a non-negative number.')
    for field in COUNT_FIELDS:
        try:
            values[field] = parse_count(data.get(field, ''))
        except ValueError:
            errors.append(f'{COUNT_FIELDS[field].replace("_", " ")} must be a non-negative whole number.')
    return values, errors


def validate_pilot_data(data):
    values = {
        'full_name': str(data.get('full_name', '') or '').strip(),
        'licence_number': str(data.get('licence_number', '') or '').strip().upper(),
        'licence_type': str(data.get('licence_type', '') or '').strip(),
        'medical_class': str(data.get('medical_class', '') or '').strip(),
        'medical_single_pilot_passengers': str(
            data.get('medical_single_pilot_passengers', '') or ''
        ).strip().casefold() in ('1', 'true', 'yes', 'on'),
        'email': str(data.get('email', '') or '').strip(),
        'phone': str(data.get('phone', '') or '').strip(),
        'notes': str(data.get('notes', '') or '').strip(),
    }
    errors = []
    if not values['full_name']:
        errors.append('Pilot name is required.')
    if not values['licence_number']:
        errors.append('Licence number is required.')
    if values['email'] and (
        len(values['email']) > 160
        or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', values['email'])
    ):
        errors.append('Enter a valid email address.')

    raw_medical_date = str(data.get('medical_date', '') or '').strip()
    if raw_medical_date:
        try:
            values['medical_date'] = date.fromisoformat(raw_medical_date)
        except ValueError:
            values['medical_date'] = None
            errors.append('Enter a valid medical date.')
    else:
        values['medical_date'] = None

    raw_date_of_birth = str(data.get('date_of_birth', '') or '').strip()
    if raw_date_of_birth:
        try:
            values['date_of_birth'] = date.fromisoformat(raw_date_of_birth)
        except ValueError:
            values['date_of_birth'] = None
            errors.append('Enter a valid date of birth.')
    else:
        values['date_of_birth'] = None
    if values['date_of_birth']:
        if values['date_of_birth'] > date.today():
            errors.append('Date of birth cannot be in the future.')
        if values['medical_date'] and values['date_of_birth'] > values['medical_date']:
            errors.append('Date of birth must be on or before the medical issue date.')
    return values, errors


def get_pilot():
    pilot = Pilot.query.order_by(Pilot.id).first()
    if pilot is None:
        pilot = Pilot()
        db.session.add(pilot)
        db.session.commit()
    return pilot


def record_logbook_activity(action, field, new_value, summary):
    pilot = get_pilot()
    db.session.add(ChangeLog(
        table_name='logbook', record_id=pilot.id, action=action, field=field,
        new_value=new_value, summary=summary, actor=AUDIT_ACTOR.get(),
    ))
    db.session.commit()


def send_logbook_email(recipient, pilot, pdf_bytes):
    message = EmailMessage()
    message['From'] = current_app.config['SMTP_FROM_EMAIL']
    message['To'] = recipient
    message['Subject'] = 'Transport Canada Pilot Logbook'
    message.set_content(
        f'Attached is the Transport Canada pilot logbook for {pilot.full_name or "the logbook owner"}.'
    )
    message.add_attachment(
        pdf_bytes, maintype='application', subtype='pdf', filename='transport-canada-logbook.pdf',
    )

    with smtplib.SMTP(
        current_app.config['SMTP_HOST'], current_app.config['SMTP_PORT'], timeout=15,
    ) as smtp:
        if current_app.config['SMTP_USE_TLS']:
            smtp.starttls()
        if current_app.config['SMTP_USERNAME']:
            smtp.login(current_app.config['SMTP_USERNAME'], current_app.config['SMTP_PASSWORD'])
        smtp.send_message(message)


def _tenths_split(total, count):
    tenths = round(total * 10)
    quotient, remainder = divmod(tenths, count)
    return [(quotient + (index < remainder)) / 10 for index in range(count)]


def _seed_flights_if_empty():
    if db.session.query(FlightLog.id).first():
        return

    # Each type's day/night values sum to 274.2 hours; category fields are overlays.
    aircraft = (
        ('ATC-180', 2, 5.0, 0.0),
        ('C152', 6, 36.5, 6.0),
        ('C172', 12, 128.0, 22.0),
        ('C172 Float', 3, 11.5, 1.0),
        ('C172 RG', 3, 13.0, 2.2),
        ('C182', 3, 7.0, 2.0),
        ('PA-28', 11, 34.7, 5.3),
    )
    route_examples = (('CYOW', 'CYUL'), ('CYUL', 'CYQB'), ('CYOW', 'CYND'), ('CYND', 'CYOW'))
    remark_examples = ('ILS 24R practice', 'Circuit training', 'Cross-country navigation', 'Hood work')
    records = []
    sequence = 0
    for aircraft_type, count, day_total, night_total in aircraft:
        days = _tenths_split(day_total, count)
        nights = _tenths_split(night_total, count)
        for index, (day_hours, night_hours) in enumerate(zip(days, nights)):
            sequence += 1
            is_multi_crew = aircraft_type == 'ATC-180'
            data = {
                'flight_date': date.today() - timedelta(days=(40 - sequence) * 2),
                'aircraft_type': aircraft_type,
                'registration': f'C-G{aircraft_type[:2].replace("-", "X").upper()}{index + 1:02d}',
                'departure': route_examples[(sequence - 1) % len(route_examples)][0],
                'arrival': route_examples[(sequence - 1) % len(route_examples)][1],
                'first_pilot': 'Alex Morgan',
                'second_pilot': 'Jamie Lee' if index % 3 == 0 else '',
                'remarks': remark_examples[(sequence - 1) % len(remark_examples)],
                'crew_role': 'PM' if is_multi_crew and index % 4 == 0 else 'Split' if sequence % 5 == 0 else 'PF',
                'day_takeoffs': int(bool(day_hours)), 'day_landings': int(bool(day_hours)),
                'night_takeoffs': int(bool(night_hours)), 'night_landings': int(bool(night_hours)),
                'instrument_approaches': int(sequence % 4 == 0),
                **{field: 0.0 for field in HOUR_FIELDS},
            }
            day_dual_field = 'multi_day_dual' if aircraft_type == 'ATC-180' else 'single_day_dual'
            day_pic_field = 'multi_day_pic' if is_multi_crew else 'single_day_pic'
            day_copilot_field = 'multi_day_co_pilot' if is_multi_crew else 'single_day_co_pilot'
            night_dual_field = 'multi_night_dual' if aircraft_type == 'ATC-180' else 'single_night_dual'
            night_pic_field = 'multi_night_pic' if is_multi_crew else 'single_night_pic'
            night_copilot_field = 'multi_night_co_pilot' if is_multi_crew else 'single_night_co_pilot'
            is_dual = index % 4 == 0
            is_copilot = is_multi_crew and index % 2 == 1 and not is_dual
            data[day_dual_field if is_dual else day_copilot_field if is_copilot else day_pic_field] = day_hours
            if night_hours:
                data[night_dual_field if is_dual else night_copilot_field if is_copilot else night_pic_field] = night_hours
            if is_copilot:
                data['pic_us'] = day_hours + night_hours
            if aircraft_type == 'C172 Float':
                data['seaplane'] = day_hours + night_hours
            if sequence % 3 == 0:
                data['cross_country'] = day_hours + night_hours
            if sequence % 5 == 0:
                data['ifr'] = min(day_hours + night_hours, 1.0)
            if sequence % 7 == 0:
                data['hood'] = min(day_hours + night_hours, 0.7)
            if sequence == 1:
                data['simulator'] = 0.5
            records.append(FlightLog(**data))
    db.session.add_all(records)
    db.session.commit()


def _seed_pilot_if_empty():
    if Pilot.query.first():
        return
    pilot = Pilot(
        full_name='Alex Morgan', licence_number='PILOT-0001', licence_type='Private Pilot Licence',
        medical_class='Category 3', medical_date=date.today() - timedelta(days=180),
        date_of_birth=date(1985, 6, 15),
    )
    rating_categories = {
        'ATC-180': 'SEL', 'C152': 'SEL', 'C172': 'SEL', 'C172 Float': 'Float',
        'C172 RG': 'Complex', 'C182': 'SEL', 'PA-28': 'SEL',
    }
    pilot.type_ratings = [
        TypeRating(aircraft_type=aircraft_type, category=category)
        for aircraft_type, category in rating_categories.items()
    ]
    db.session.add(pilot)
    db.session.commit()


def seed_if_empty():
    _seed_flights_if_empty()
    _seed_pilot_if_empty()


def _build_summary(flights):
    by_type = {}
    for flight in flights:
        row = by_type.setdefault(flight.aircraft_type or 'Unspecified', {
            'aircraft_type': flight.aircraft_type or 'Unspecified',
            'day_dual': 0.0, 'day_pic': 0.0, 'day_co_pilot': 0.0,
            'night_dual': 0.0, 'night_pic': 0.0, 'night_co_pilot': 0.0, 'co_pilot': 0.0,
            'pic_us': 0.0, 'seaplane': 0.0, 'ifr': 0.0, 'hood': 0.0, 'simulator': 0.0,
            'cross_country': 0.0, 'total': 0.0,
        })
        row['day_dual'] += flight.day_dual
        row['day_pic'] += flight.day_pic
        row['day_co_pilot'] += flight.day_co_pilot
        row['night_dual'] += flight.night_dual
        row['night_pic'] += flight.night_pic
        row['night_co_pilot'] += flight.night_co_pilot
        row['co_pilot'] += flight.co_pilot_time
        row['pic_us'] += flight.pic_us
        row['seaplane'] += flight.seaplane
        row['ifr'] += flight.ifr
        row['hood'] += flight.hood
        row['simulator'] += flight.simulator
        row['cross_country'] += flight.cross_country
        row['total'] += flight.total_time

    rows = sorted(by_type.values(), key=lambda row: row['aircraft_type'].casefold())
    columns = (
        'day_dual', 'day_pic', 'day_co_pilot', 'night_dual', 'night_pic', 'night_co_pilot',
        'co_pilot', 'pic_us', 'seaplane', 'ifr', 'hood', 'simulator', 'cross_country', 'total',
    )
    grand_total = {column: sum(row[column] for row in rows) for column in columns}
    grand_total['aircraft_type'] = 'Grand Total'
    return rows, grand_total


def _months_before(value, months):
    month_index = value.month - 1 - months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _counts_as_pilot_flying(flight):
    if flight.is_pilot_flying:
        return True
    return not flight.crew_role and (flight.day_pic + flight.night_pic + flight.day_dual + flight.night_dual > 0)


def build_currency(flights, today=None):
    today = today or date.today()
    passenger_start = today - timedelta(days=90)
    instrument_start = _months_before(today, 6)
    recent_flights = [
        flight for flight in flights
        if passenger_start <= flight.flight_date <= today and _counts_as_pilot_flying(flight)
    ]
    instrument_flights = [
        flight for flight in flights
        if instrument_start <= flight.flight_date <= today
    ]
    pilot_flying_instrument_flights = [flight for flight in instrument_flights if _counts_as_pilot_flying(flight)]
    day = {
        'takeoffs': sum(flight.day_takeoffs for flight in recent_flights),
        'landings': sum(flight.day_landings for flight in recent_flights),
    }
    night = {
        'takeoffs': sum(flight.night_takeoffs for flight in recent_flights),
        'landings': sum(flight.night_landings for flight in recent_flights),
    }
    day['current'] = day['takeoffs'] >= 5 and day['landings'] >= 5
    night['current'] = night['takeoffs'] >= 5 and night['landings'] >= 5
    instrument = {
        'hours': sum(flight.ifr + flight.hood + flight.simulator for flight in instrument_flights),
        'approaches': sum(flight.instrument_approaches for flight in pilot_flying_instrument_flights),
    }
    instrument['current'] = instrument['hours'] >= 6 and instrument['approaches'] >= 6
    return {'day': day, 'night': night, 'instrument': instrument}


def build_medical_currency(pilot, today=None):
    today = today or date.today()
    expiry_date = pilot.medical_expiry_date
    days_remaining = (expiry_date - today).days if expiry_date else None
    if days_remaining is None:
        status = 'unknown'
        label = 'Expiry unknown'
    elif days_remaining < 0:
        status = 'expired'
        label = f'Expired {abs(days_remaining)} days ago'
    elif days_remaining <= 30:
        status = 'expiring'
        label = 'Expires today' if days_remaining == 0 else f'Expires in {days_remaining} days'
    else:
        status = 'valid'
        label = f'{days_remaining} days remaining'
    return {
        'expiry': expiry_date, 'days_remaining': days_remaining, 'status': status,
        'validity_months': pilot.medical_validity_months, 'label': label,
    }


def _csv_value(flight, column):
    if column == 'Date':
        return flight.flight_date.isoformat()
    attributes = {
        'Type': 'aircraft_type', 'Registration': 'registration', 'Departure': 'departure',
        'Arrival': 'arrival', '1st_Pilot': 'first_pilot', '2nd_Pilot': 'second_pilot',
        'Crew_Role': 'crew_role', 'Remarks': 'remarks',
    }
    if column in attributes:
        return getattr(flight, attributes[column]) or ''
    if column in _csv_field_map():
        return getattr(flight, _csv_field_map()[column])
    if column in COUNT_FIELDS.values():
        attribute = next(field for field, name in COUNT_FIELDS.items() if name == column)
        return getattr(flight, attribute)
    raise KeyError(f'Unsupported CSV column: {column}')


def _ensure_schema():
    columns = {column['name'] for column in inspect(db.engine).get_columns('flight_logs')}
    column_renames = {
        'Single_Day_Pilot_Flying': 'Single_Day_PIC',
        'Singel_Day_Pilot_Monitory': 'Single_Day_Co_Pilot',
        'Single_Night_Pilot_Flying': 'Single_Night_PIC',
        'Single_Night_Pilot_Monitory': 'Single_Night_Co_Pilot',
        'Multi_Day_Pilot_Flying': 'Multi_Day_PIC',
        'Multi_Day_Pilot_Monitory': 'Multi_Day_Co_Pilot',
        'Multi_Night_Pilot_Flying': 'Multi_Night_PIC',
        'Multi_Night_Pilot_Monitory': 'Multi_Night_Co_Pilot',
    }
    missing_columns = {
        'Departure': 'VARCHAR(8) NOT NULL DEFAULT \'\'',
        'Arrival': 'VARCHAR(8) NOT NULL DEFAULT \'\'',
        'PIC_Under_Supervision': 'FLOAT NOT NULL DEFAULT 0.0',
        'Crew_Role': 'VARCHAR(8) NOT NULL DEFAULT \'\'',
        'Day_Takeoffs': 'INTEGER NOT NULL DEFAULT 0',
        'Day_Landings': 'INTEGER NOT NULL DEFAULT 0',
        'Night_Takeoffs': 'INTEGER NOT NULL DEFAULT 0',
        'Night_Landings': 'INTEGER NOT NULL DEFAULT 0',
        'Instrument_Approaches': 'INTEGER NOT NULL DEFAULT 0',
    }
    airports_added = 'Departure' not in columns or 'Arrival' not in columns
    with db.engine.begin() as connection:
        for old_name, new_name in column_renames.items():
            if old_name not in columns or new_name in columns:
                continue
            try:
                connection.execute(text(f'ALTER TABLE flight_logs RENAME COLUMN "{old_name}" TO "{new_name}"'))
                columns.remove(old_name)
                columns.add(new_name)
            except OperationalError:
                connection.execute(text(f'ALTER TABLE flight_logs ADD COLUMN "{new_name}" FLOAT NOT NULL DEFAULT 0.0'))
                connection.execute(text(f'UPDATE flight_logs SET "{new_name}" = "{old_name}"'))
                columns.add(new_name)

        missing_columns = {name: definition for name, definition in missing_columns.items() if name not in columns}
        for name, definition in missing_columns.items():
            connection.execute(text(f'ALTER TABLE flight_logs ADD COLUMN "{name}" {definition}'))
            columns.add(name)

        if airports_added and 'Remarks' in columns:
            rows = connection.execute(text('SELECT id, "Departure", "Arrival", "Remarks" FROM flight_logs')).mappings()
            for row in rows:
                if row['Departure'] or row['Arrival']:
                    continue
                route = re.fullmatch(r'\s*([A-Za-z0-9]{3,4})\s*→\s*([A-Za-z0-9]{3,4})\s*', row['Remarks'] or '')
                if route:
                    connection.execute(
                        text('UPDATE flight_logs SET "Departure" = :departure, "Arrival" = :arrival, "Remarks" = :remarks WHERE id = :id'),
                        {'departure': route.group(1).upper(), 'arrival': route.group(2).upper(), 'remarks': '', 'id': row['id']},
                    )

        if inspect(connection).has_table('pilot_profile'):
            pilot_columns = {
                column['name'] for column in inspect(connection).get_columns('pilot_profile')
            }
            for name, definition in {
                'Date_Of_Birth': 'DATE',
                'Medical_Single_Pilot_Passengers': 'BOOLEAN NOT NULL DEFAULT 0',
            }.items():
                if name not in pilot_columns:
                    connection.execute(text(f'ALTER TABLE pilot_profile ADD COLUMN "{name}" {definition}'))

        if inspect(connection).has_table('change_log'):
            change_log_columns = {
                column['name'] for column in inspect(connection).get_columns('change_log')
            }
            if 'Actor' not in change_log_columns:
                connection.execute(text(
                    'ALTER TABLE change_log ADD COLUMN "Actor" VARCHAR(160) NOT NULL DEFAULT \'system\''
                ))

        if inspect(connection).has_table('user_accounts'):
            connection.execute(text(
                'CREATE UNIQUE INDEX IF NOT EXISTS uq_user_accounts_single_holder '
                'ON user_accounts ("Role") WHERE "Role" = \'holder\''
            ))

        timestamp = utcnow().replace(tzinfo=None).isoformat(sep=' ')
        for table_name in ('flight_logs', 'pilot_profile', 'type_ratings', 'change_log'):
            if not inspect(connection).has_table(table_name):
                continue
            table_columns = {column['name'] for column in inspect(connection).get_columns(table_name)}
            for column_name in ('Created_At', 'Updated_At'):
                if column_name not in table_columns:
                    connection.execute(text(f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" DATETIME'))
                connection.execute(
                    text(f'UPDATE "{table_name}" SET "{column_name}" = :timestamp WHERE "{column_name}" IS NULL'),
                    {'timestamp': timestamp},
                )

        connection.execute(text(
            "CREATE TRIGGER IF NOT EXISTS change_log_block_update BEFORE UPDATE ON change_log "
            "BEGIN SELECT RAISE(ABORT, 'change log entries are immutable'); END"
        ))
        connection.execute(text(
            "CREATE TRIGGER IF NOT EXISTS change_log_block_delete BEFORE DELETE ON change_log "
            "BEGIN SELECT RAISE(ABORT, 'change log entries are immutable'); END"
        ))


def create_app(test_config=None):
    load_dotenv(DOTENV_PATH, override=False)
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get('SECRET_KEY', 'flightlog-local-session-key'),
        SQLALCHEMY_DATABASE_URI=f'sqlite:///{Path(app.instance_path) / "logbook.db"}',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,
        AUTH_ENABLED=os.environ.get('AUTH_ENABLED', 'true').strip().casefold() not in ('0', 'false', 'no', 'off'),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', 'false').strip().casefold() not in ('0', 'false', 'no', 'off'),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=int(os.environ.get('SESSION_LIFETIME_HOURS', '12'))),
        LOGIN_MAX_ATTEMPTS=int(os.environ.get('LOGIN_MAX_ATTEMPTS', '5')),
        LOGIN_LOCKOUT_MINUTES=int(os.environ.get('LOGIN_LOCKOUT_MINUTES', '15')),
        WEBAUTHN_RP_ID=os.environ.get('WEBAUTHN_RP_ID', 'localhost').strip(),
        WEBAUTHN_RP_NAME=os.environ.get('WEBAUTHN_RP_NAME', 'FlightLog Pro').strip(),
        WEBAUTHN_ORIGINS=os.environ.get(
            'WEBAUTHN_ORIGINS', 'http://localhost:8000,http://localhost:5000,http://localhost',
        ),
        SEED_DATABASE=os.environ.get('SEED_DATABASE', 'true').strip().casefold() not in ('0', 'false', 'no', 'off'),
        SMTP_HOST=os.environ.get('SMTP_HOST', ''),
        SMTP_PORT=int(os.environ.get('SMTP_PORT', '587')),
        SMTP_USERNAME=os.environ.get('SMTP_USERNAME', ''),
        SMTP_PASSWORD=os.environ.get('SMTP_PASSWORD', ''),
        SMTP_FROM_EMAIL=os.environ.get('SMTP_FROM_EMAIL', ''),
        SMTP_USE_TLS=os.environ.get('SMTP_USE_TLS', 'true').strip().casefold() not in ('0', 'false', 'no'),
    )
    if test_config:
        app.config.update(test_config)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    db.init_app(app)
    app.jinja_env.filters['fmt1'] = lambda value: f'{(value or 0):.1f}'
    app.jinja_env.filters['fmt_utc'] = lambda value: (
        value.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if value else '—'
    )

    with app.app_context():
        db.create_all()
        _ensure_schema()
        if app.config['SEED_DATABASE']:
            seed_if_empty()

    register_auth(app)

    def total_flight_hours():
        return sum(flight.total_time for flight in FlightLog.query.all())

    def render_flight_form(title, form_data, flight=None, errors=None, status=200):
        aircraft_types = [value[0] for value in db.session.query(FlightLog.aircraft_type).filter(FlightLog.aircraft_type != '').distinct().order_by(FlightLog.aircraft_type).all()]
        hour_values = {
            field: form_data.get(field, getattr(flight, field) if flight else '0.0')
            for field in HOUR_FIELDS
        }
        count_values = {
            field: form_data.get(field, getattr(flight, field) if flight else 0)
            for field in COUNT_FIELDS
        }
        return render_template(
            'flight_form.html', title=title, form_data=form_data, flight=flight,
            aircraft_types=aircraft_types, errors=errors or [], total_hours=total_flight_hours(),
            hour_labels=HOUR_FIELD_LABELS, hour_values=hour_values, count_values=count_values,
            hour_groups=(
                ('Single-Engine Time', HOUR_FIELDS[:6]),
                ('Multi-Engine Time', HOUR_FIELDS[6:12]),
                ('Special Categories & Instrument', HOUR_FIELDS[12:]),
            ),
        ), status

    @app.route('/')
    def dashboard():
        flights = FlightLog.query.order_by(FlightLog.flight_date.desc(), FlightLog.id.desc()).all()
        pilot = get_pilot()
        summary_rows, grand_total = _build_summary(flights)
        chart_rows = []
        denominator = grand_total['total'] or 1.0
        for row in summary_rows:
            day_hours = row['day_dual'] + row['day_pic'] + row['day_co_pilot']
            night_hours = row['night_dual'] + row['night_pic'] + row['night_co_pilot']
            chart_rows.append({
                'aircraft_type': row['aircraft_type'], 'day': day_hours, 'night': night_hours,
                'day_width': day_hours / denominator * 100, 'night_width': night_hours / denominator * 100,
                'total': row['total'],
            })
        return render_template(
            'dashboard.html', flights=flights, summary_rows=summary_rows, grand_total=grand_total,
            chart_rows=chart_rows, total_hours=grand_total['total'],
            day_hours=grand_total['day_dual'] + grand_total['day_pic'] + grand_total['day_co_pilot'],
            night_hours=grand_total['night_dual'] + grand_total['night_pic'] + grand_total['night_co_pilot'],
            ifr_hours=grand_total['ifr'],
            float_hours=grand_total['seaplane'], recent_flights=flights[:5],
            currency={**build_currency(flights), 'medical': build_medical_currency(pilot)},
        )

    @app.route('/logbook')
    def logbook():
        filters = build_logbook_filters(request.args)
        query = FlightLog.query
        for field, value in filters.items():
            if value:
                query = query.filter(getattr(FlightLog, field).ilike(f'%{value}%'))

        filtered_count = query.count()
        total_count = FlightLog.query.count()
        per_page = parse_per_page(request.args.get('per_page', DEFAULT_PER_PAGE))
        total_pages = max(1, math.ceil(filtered_count / per_page)) if per_page else 1
        page = min(parse_page(request.args.get('page')), total_pages)
        ordered_query = query.order_by(FlightLog.flight_date.desc(), FlightLog.id.desc())
        if per_page:
            flights = ordered_query.limit(per_page).offset((page - 1) * per_page).all()
        else:
            flights = ordered_query.all()

        range_start = ((page - 1) * per_page + 1 if per_page else 1) if filtered_count else 0
        range_end = min(page * per_page, filtered_count) if per_page else filtered_count
        filter_options = {}
        for field in LOGBOOK_FILTER_FIELDS:
            column = getattr(FlightLog, field)
            filter_options[field] = [
                value for (value,) in FlightLog.query.with_entities(column)
                .filter(column != '').distinct().order_by(column).all()
            ]
        return render_template(
            'logbook.html', flights=flights, total_hours=total_flight_hours(), filters=filters,
            has_filters=any(filters.values()), page=page, per_page=per_page,
            per_page_options=PER_PAGE_OPTIONS, total_pages=total_pages,
            filtered_count=filtered_count, total_count=total_count,
            range_start=range_start, range_end=range_end, filter_options=filter_options,
        )

    @app.route('/changelog')
    def changelog():
        total_count = ChangeLog.query.count()
        per_page = parse_per_page(request.args.get('per_page', DEFAULT_PER_PAGE))
        total_pages = max(1, math.ceil(total_count / per_page)) if per_page else 1
        page = min(parse_page(request.args.get('page')), total_pages)
        query = ChangeLog.query.order_by(ChangeLog.created_at.desc(), ChangeLog.id.desc())
        if per_page:
            entries = query.limit(per_page).offset((page - 1) * per_page).all()
        else:
            entries = query.all()
        range_start = ((page - 1) * per_page + 1 if per_page else 1) if total_count else 0
        range_end = min(page * per_page, total_count) if per_page else total_count
        return render_template(
            'changelog.html', entries=entries, total_hours=total_flight_hours(), page=page,
            per_page=per_page, total_pages=total_pages, total_count=total_count,
            range_start=range_start, range_end=range_end,
        )

    @app.route('/pilot')
    def pilot():
        return render_template('pilot.html', pilot=get_pilot(), total_hours=total_flight_hours())

    @app.route('/pilot/edit', methods=['GET', 'POST'])
    def edit_pilot():
        profile = get_pilot()
        if request.method == 'POST':
            values, errors = validate_pilot_data(request.form)
            if errors:
                return render_template(
                    'pilot_form.html', pilot=profile, form_data=request.form, errors=errors,
                    total_hours=total_flight_hours(),
                ), 400
            for key, value in values.items():
                setattr(profile, key, value)
            db.session.commit()
            flash('Pilot profile updated.', 'success')
            return redirect(url_for('pilot'))
        return render_template('pilot_form.html', pilot=profile, form_data={}, errors=[], total_hours=total_flight_hours())

    @app.route('/pilot/rating/new', methods=['POST'])
    def add_type_rating():
        profile = get_pilot()
        aircraft_type = str(request.form.get('aircraft_type', '') or '').strip()
        category = str(request.form.get('category', '') or '').strip().upper()
        issued_date_value = str(request.form.get('issued_date', '') or '').strip()
        notes = str(request.form.get('notes', '') or '').strip()
        if not aircraft_type:
            flash('Aircraft type is required for a rating.', 'error')
            return redirect(url_for('pilot'))
        if any(
            rating.aircraft_type.casefold() == aircraft_type.casefold()
            and rating.category.casefold() == category.casefold()
            for rating in profile.type_ratings
        ):
            flash('That type rating is already listed.', 'error')
            return redirect(url_for('pilot'))
        issued_date = None
        if issued_date_value:
            try:
                issued_date = date.fromisoformat(issued_date_value)
            except ValueError:
                flash('Enter a valid rating issue date.', 'error')
                return redirect(url_for('pilot'))
        db.session.add(TypeRating(
            pilot_id=profile.id, aircraft_type=aircraft_type, category=category,
            issued_date=issued_date, notes=notes,
        ))
        db.session.commit()
        flash('Type rating added.', 'success')
        return redirect(url_for('pilot'))

    @app.route('/pilot/rating/<int:rating_id>/delete', methods=['POST'])
    def delete_type_rating(rating_id):
        rating = db.get_or_404(TypeRating, rating_id)
        db.session.delete(rating)
        db.session.commit()
        flash('Type rating removed.', 'success')
        return redirect(url_for('pilot'))

    @app.route('/flight/new', methods=['GET', 'POST'])
    def add_flight():
        if request.method == 'POST':
            values, errors = validate_flight_data(request.form)
            if errors:
                return render_flight_form('Add New Flight', request.form, errors=errors, status=400)
            db.session.add(FlightLog(**values))
            db.session.commit()
            flash('Flight added to your logbook.', 'success')
            return redirect(url_for('logbook'))
        return render_flight_form('Add New Flight', {})

    @app.route('/flight/<int:flight_id>/edit', methods=['GET', 'POST'])
    def edit_flight(flight_id):
        flight = db.get_or_404(FlightLog, flight_id)
        if request.method == 'POST':
            values, errors = validate_flight_data(request.form)
            if errors:
                return render_flight_form('Edit Flight', request.form, flight=flight, errors=errors, status=400)
            for key, value in values.items():
                setattr(flight, key, value)
            db.session.commit()
            flash('Flight updated.', 'success')
            return redirect(url_for('logbook'))
        return render_flight_form('Edit Flight', {}, flight=flight)

    @app.route('/flight/<int:flight_id>/delete', methods=['POST'])
    def delete_flight(flight_id):
        flight = db.get_or_404(FlightLog, flight_id)
        db.session.delete(flight)
        db.session.commit()
        flash('Flight deleted.', 'success')
        return redirect(url_for('logbook'))

    @app.route('/export.pdf')
    def export_pdf():
        pilot = get_pilot()
        flights = FlightLog.query.order_by(FlightLog.flight_date, FlightLog.id).all()
        pdf_bytes = build_logbook_pdf(pilot, flights)
        record_logbook_activity('export', 'Format', 'PDF', 'Logbook PDF created and exported')
        return Response(
            pdf_bytes, mimetype='application/pdf',
            headers={'Content-Disposition': 'attachment; filename=transport-canada-logbook.pdf'},
        )

    @app.route('/export.csv')
    def export_csv():
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(CSV_COLUMNS)
        for flight in FlightLog.query.order_by(FlightLog.flight_date, FlightLog.id).all():
            writer.writerow([_csv_value(flight, column) for column in CSV_COLUMNS])
        record_logbook_activity('export', 'Format', 'CSV', 'Logbook CSV exported')
        return Response(
            output.getvalue(), mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename=flight-logbook.csv'},
        )

    @app.route('/logbook/email', methods=['GET', 'POST'])
    def email_logbook():
        pilot = get_pilot()
        smtp_configured = bool(current_app.config['SMTP_HOST'] and current_app.config['SMTP_FROM_EMAIL'])
        recipient = pilot.email or ''
        error = ''
        status = 200
        if request.method == 'POST':
            recipient = str(request.form.get('recipient', '') or '').strip()
            if len(recipient) > 254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', recipient):
                error = 'Enter a valid recipient email address.'
                status = 400
            elif not smtp_configured:
                error = 'Email delivery is not configured. Set SMTP_HOST and SMTP_FROM_EMAIL, then try again.'
                status = 503
            else:
                flights = FlightLog.query.order_by(FlightLog.flight_date, FlightLog.id).all()
                pdf_bytes = build_logbook_pdf(pilot, flights)
                record_logbook_activity('export', 'Format', 'PDF', 'Logbook PDF created for email')
                try:
                    send_logbook_email(recipient, pilot, pdf_bytes)
                except (OSError, smtplib.SMTPException):
                    db.session.rollback()
                    current_app.logger.exception('Could not send logbook PDF by email')
                    error = 'The logbook email could not be sent. Check the SMTP settings and try again.'
                    status = 502
                else:
                    record_logbook_activity(
                        'email', 'Recipient', recipient, f'Logbook emailed to {recipient}',
                    )
                    flash(f'Logbook PDF emailed to {recipient}.', 'success')
                    return redirect(url_for('logbook'))
        return render_template(
            'email_logbook.html', pilot=pilot, recipient=recipient, error=error,
            smtp_configured=smtp_configured, total_hours=total_flight_hours(),
        ), status

    @app.route('/import', methods=['POST'])
    def import_csv():
        upload = request.files.get('file')
        if not upload or not upload.filename:
            flash('Choose a CSV file to import.', 'error')
            return redirect(url_for('logbook'))
        try:
            text = upload.stream.read().decode('utf-8-sig')
            reader = csv.DictReader(io.StringIO(text))
            headers = set(reader.fieldnames or [])
            if not {'Date', 'Type'}.issubset(headers):
                raise ValueError('CSV must include at least the Date and Type columns.')
            imported, invalid = [], 0
            csv_fields = _csv_field_map()
            for row in reader:
                data = {
                    'date': row.get('Date'), 'aircraft_type': row.get('Type'),
                    'registration': row.get('Registration'), 'departure': row.get('Departure'),
                    'arrival': row.get('Arrival'), 'first_pilot': row.get('1st_Pilot'),
                    'second_pilot': row.get('2nd_Pilot'), 'remarks': row.get('Remarks'),
                    'crew_role': row.get('Crew_Role', ''),
                }
                for field in HOUR_FIELDS:
                    csv_name = next(name for name, value in csv_fields.items() if value == field)
                    legacy_names = LEGACY_CSV_ALIASES.get(csv_name, ())
                    data[field] = row.get(csv_name, next((row[name] for name in legacy_names if name in row), ''))
                for field, csv_name in COUNT_FIELDS.items():
                    data[field] = row.get(csv_name, '')
                values, errors = validate_flight_data(data)
                if errors:
                    invalid += 1
                else:
                    imported.append(FlightLog(**values))
        except (UnicodeDecodeError, csv.Error, ValueError) as error:
            flash(f'Could not import CSV: {error}', 'error')
            return redirect(url_for('logbook'))
        db.session.add_all(imported)
        db.session.commit()
        flash(f'Imported {len(imported)} flight(s); skipped {invalid} invalid row(s).', 'success' if not invalid else 'error')
        return redirect(url_for('logbook'))

    return app


def _csv_field_map():
    return {
        'Single_Day_Dual': 'single_day_dual', 'Single_Day_PIC': 'single_day_pic',
        'Single_Day_Co_Pilot': 'single_day_co_pilot',
        'Single_Night_Dual': 'single_night_dual', 'Single_Night_PIC': 'single_night_pic',
        'Single_Night_Co_Pilot': 'single_night_co_pilot',
        'Multi_Day_Dual': 'multi_day_dual', 'Multi_Day_PIC': 'multi_day_pic',
        'Multi_Day_Co_Pilot': 'multi_day_co_pilot',
        'Multi_Night_Dual': 'multi_night_dual', 'Multi_Night_PIC': 'multi_night_pic',
        'Multi_Night_Co_Pilot': 'multi_night_co_pilot',
        'Seaplane': 'seaplane', 'Cross_Country': 'cross_country', 'IFR': 'ifr',
        'Hood': 'hood', 'Simulator': 'simulator', 'PIC_Under_Supervision': 'pic_us',
    }


app = create_app()


if __name__ == '__main__':
    app.run(debug=True)
