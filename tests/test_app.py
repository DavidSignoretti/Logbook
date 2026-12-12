import csv
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import (
    CSV_COLUMNS, _build_summary, _ensure_schema, app as default_app, build_currency, build_logbook_filters,
    build_pdf_pages,
    create_app, parse_count, parse_hours, parse_page, parse_per_page,
)
from models import ChangeLog, FlightLog, HOUR_FIELDS, ImmutableChangeLogError, Pilot, TypeRating, db


class FlightLogAppTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        with default_app.app_context():
            db.session.remove()
            db.engine.dispose()

    def setUp(self):
        self.app = create_app({
            'TESTING': True,
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.drop_all()
            db.create_all()
            _ensure_schema()
            from app import seed_if_empty
            seed_if_empty()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def test_seed_totals_and_matrix_columns(self):
        with self.app.app_context():
            database_columns = {
                column.name for column in FlightLog.__table__.columns
                if column.name not in ('id', 'Created_At', 'Updated_At')
            }
            self.assertEqual(database_columns, set(CSV_COLUMNS))
            flights = FlightLog.query.all()
            self.assertEqual(len(flights), 40)
            self.assertEqual(round(sum(flight.total_time for flight in flights), 1), 274.2)
            self.assertTrue(all(flight.departure and flight.arrival for flight in flights))
            self.assertFalse(any('→' in flight.remarks for flight in flights))
            rows, grand = _build_summary(flights)
            by_type = {row['aircraft_type']: row['total'] for row in rows}
            self.assertEqual({key: round(value, 1) for key, value in by_type.items()}, {
                'ATC-180': 5.0, 'C152': 42.5, 'C172': 150.0, 'C172 Float': 12.5,
                'C172 RG': 15.2, 'C182': 9.0, 'PA-28': 40.0,
            })
            for column in ('day_dual', 'day_pic', 'day_co_pilot', 'night_dual', 'night_pic', 'night_co_pilot', 'co_pilot', 'pic_us', 'seaplane', 'ifr', 'hood', 'simulator', 'cross_country', 'total'):
                self.assertAlmostEqual(grand[column], sum(row[column] for row in rows), places=7)
            self.assertAlmostEqual(grand['day_dual'] + grand['day_pic'] + grand['day_co_pilot'], 235.7, places=7)
            self.assertAlmostEqual(grand['night_dual'] + grand['night_pic'] + grand['night_co_pilot'], 38.5, places=7)
            self.assertIn(b'<th>Co-Pilot</th><th>PIC U/S</th>', self.client.get('/').data)

    def test_seed_can_be_disabled_for_an_empty_production_database(self):
        production_app = create_app({
            'TESTING': True,
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
            'SEED_DATABASE': False,
        })
        with production_app.app_context():
            self.assertEqual(FlightLog.query.count(), 0)
            self.assertEqual(Pilot.query.count(), 0)
            self.assertEqual(TypeRating.query.count(), 0)
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def test_timestamps_are_utc_and_edits_are_audited(self):
        with self.app.app_context():
            flight = FlightLog.query.first()
            pilot = Pilot.query.first()
            rating = TypeRating.query.first()
            self.assertEqual(ChangeLog.query.count(), 0)
            for record in (flight, pilot, rating):
                self.assertIsNotNone(record.created_at.tzinfo)
                self.assertEqual(record.created_at.utcoffset(), timedelta(0))
                self.assertIsNotNone(record.updated_at.tzinfo)
                self.assertEqual(record.updated_at.utcoffset(), timedelta(0))
            flight_id = flight.id
            old_type = flight.aircraft_type
            created_at = flight.created_at
            updated_at = flight.updated_at

        time.sleep(0.01)
        response = self.client.post(f'/flight/{flight_id}/edit', data={
            'date': '2025-04-04', 'aircraft_type': 'Audit C172', 'registration': 'c-audit',
        })
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            flight = db.session.get(FlightLog, flight_id)
            self.assertEqual(flight.created_at, created_at)
            self.assertGreater(flight.updated_at, updated_at)
            entries = ChangeLog.query.filter_by(table_name='flight_logs', record_id=flight_id, action='update').all()
            type_change = next(entry for entry in entries if entry.field == 'Type')
            self.assertEqual((type_change.old_value, type_change.new_value), (old_type, 'Audit C172'))
            self.assertTrue(all(entry.field not in ('Created_At', 'Updated_At') for entry in entries))
        changelog = self.client.get('/changelog')
        self.assertEqual(changelog.status_code, 200)
        self.assertIn(b'Change Log', changelog.data)
        self.assertIn(b'Audit C172', changelog.data)
        self.assertIn(b'UTC', changelog.data)

    def test_deletion_is_audited_and_change_log_is_immutable(self):
        with self.app.app_context():
            flight_id = FlightLog.query.first().id
        response = self.client.post(f'/flight/{flight_id}/delete')
        self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            deletion = ChangeLog.query.filter_by(
                table_name='flight_logs', record_id=flight_id, action='delete',
            ).one()
            self.assertEqual(deletion.field, 'Record')
            self.assertEqual(json.loads(deletion.old_value)['Type'], 'ATC-180')
            log_id = deletion.id

            entry = db.session.get(ChangeLog, log_id)
            entry.summary = 'tampered'
            with self.assertRaises(ImmutableChangeLogError):
                db.session.commit()
            db.session.rollback()

            entry = db.session.get(ChangeLog, log_id)
            db.session.delete(entry)
            with self.assertRaises(ImmutableChangeLogError):
                db.session.commit()
            db.session.rollback()

            with self.assertRaises(IntegrityError):
                db.session.execute(text('UPDATE change_log SET Summary = :summary WHERE id = :id'), {
                    'summary': 'tampered', 'id': log_id,
                })
                db.session.commit()
            db.session.rollback()
            with self.assertRaises(IntegrityError):
                db.session.execute(text('DELETE FROM change_log WHERE id = :id'), {'id': log_id})
                db.session.commit()
            db.session.rollback()
            self.assertIsNotNone(db.session.get(ChangeLog, log_id))

    def test_dashboard_and_form_render(self):
        dashboard = self.client.get('/')
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'274.2', dashboard.data)
        self.assertIn(b'Aircraft Type Summary', dashboard.data)
        form = self.client.get('/flight/new')
        self.assertEqual(form.status_code, 200)
        self.assertIn(b'Single Day PIC', form.data)
        self.assertIn(b'Single Day Co-Pilot', form.data)
        self.assertIn(b'name="crew_role"', form.data)
        self.assertIn(b'name="instrument_approaches"', form.data)
        self.assertIn(b'CURRENCY & RECENCY', dashboard.data)
        self.assertIn(b'name="departure"', form.data)
        self.assertIn(b'name="arrival"', form.data)
        logbook = self.client.get('/logbook')
        self.assertEqual(logbook.status_code, 200)
        self.assertIn(b'name="departure"', logbook.data)
        self.assertIn(b'name="arrival"', logbook.data)

    def test_logbook_defaults_to_twenty_rows_and_supports_pagination(self):
        with self.app.app_context():
            ordered_flights = FlightLog.query.order_by(FlightLog.flight_date.desc(), FlightLog.id.desc()).all()
            first_registration = ordered_flights[0].registration
            eleventh_registration = ordered_flights[10].registration
            twenty_first_registration = ordered_flights[20].registration

        first_page = self.client.get('/logbook')
        self.assertEqual(first_page.status_code, 200)
        self.assertIn(b'Showing 1\xe2\x80\x9320 of 40', first_page.data)
        self.assertEqual(first_page.data.count(b'class="currency-count-cell"'), 20)
        first_page_text = first_page.get_data(as_text=True)
        first_page_rows = first_page_text.split('<tbody>', 1)[1].split('</tbody>', 1)[0]
        self.assertIn(first_registration, first_page_rows)
        self.assertNotIn(twenty_first_registration, first_page_rows)

        second_page = self.client.get('/logbook?per_page=10&page=2')
        self.assertEqual(second_page.status_code, 200)
        self.assertIn(b'Showing 11\xe2\x80\x9320 of 40', second_page.data)
        self.assertEqual(second_page.data.count(b'class="currency-count-cell"'), 10)
        second_page_text = second_page.get_data(as_text=True)
        second_page_rows = second_page_text.split('<tbody>', 1)[1].split('</tbody>', 1)[0]
        self.assertIn(eleventh_registration, second_page_rows)
        self.assertNotIn(first_registration, second_page_rows)

        clamped_page = self.client.get('/logbook?per_page=10&page=999')
        self.assertIn(b'Showing 31\xe2\x80\x9340 of 40', clamped_page.data)
        self.assertIn(b'Page 4 of 4', clamped_page.data)

        all_rows = self.client.get('/logbook?per_page=all')
        self.assertEqual(all_rows.data.count(b'class="currency-count-cell"'), 40)
        self.assertNotIn(b'aria-label="Logbook pages"', all_rows.data)

        filtered_pages = self.client.get('/logbook?per_page=10&aircraft_type=C172')
        self.assertIn(b'aircraft_type=C172', filtered_pages.data)
        self.assertIn(b'Page 1 of', filtered_pages.data)

    def test_logbook_filters_type_registration_departure_and_arrival(self):
        with self.app.app_context():
            db.session.add(FlightLog(
                flight_date=date(2026, 12, 12), aircraft_type='FilterTarget-900',
                registration='C-FLTR', departure='CYZZ', arrival='CYXX',
            ))
            db.session.commit()

        for field, value in (
            ('aircraft_type', 'Target-900'), ('registration', 'c-fltr'),
            ('departure', 'cyzz'), ('arrival', 'CYXX'),
        ):
            with self.subTest(field=field):
                response = self.client.get('/logbook', query_string={field: value})
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'Showing 1\xe2\x80\x931 of 1', response.data)
                self.assertIn(b'FilterTarget-900', response.data)

        no_matches = self.client.get('/logbook?registration=does-not-exist')
        self.assertEqual(no_matches.status_code, 200)
        self.assertIn(b'No flights match these filters', no_matches.data)

    def test_logbook_query_parsers_and_filter_normalization(self):
        self.assertEqual(parse_per_page('10'), 10)
        self.assertEqual(parse_per_page('all'), None)
        for value in ('0', '-1', '501', 'many'):
            with self.subTest(value=value):
                self.assertEqual(parse_per_page(value), 20)
        self.assertEqual(parse_page('3'), 3)
        for value in ('0', '-2', 'page'):
            with self.subTest(value=value):
                self.assertEqual(parse_page(value), 1)
        self.assertEqual(build_logbook_filters({
            'aircraft_type': '  C172  ', 'registration': ' ', 'departure': ' CYOW ',
            'arrival': 'CYUL', 'remarks': 'ignored',
        }), {
            'aircraft_type': 'C172', 'registration': '', 'departure': 'CYOW', 'arrival': 'CYUL',
        })

    def test_pilot_page_renders_seeded_profile_and_ratings(self):
        response = self.client.get('/pilot')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Alex Morgan', response.data)
        self.assertIn(b'PILOT-0001', response.data)
        self.assertIn(b'Medical Date', response.data)
        self.assertIn(b'Type Ratings', response.data)
        self.assertIn(b'C172 Float', response.data)

    def test_pilot_profile_edit_normalizes_and_persists_values(self):
        response = self.client.post('/pilot/edit', data={
            'full_name': '  Jordan Pilot  ', 'licence_number': ' ab-123 ',
            'licence_type': 'Private', 'medical_class': 'Class 2',
            'medical_date': '2027-04-15', 'email': ' jordan@example.com ',
        })
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            pilot = Pilot.query.one()
            self.assertEqual(pilot.full_name, 'Jordan Pilot')
            self.assertEqual(pilot.licence_number, 'AB-123')
            self.assertEqual(pilot.medical_date.isoformat(), '2027-04-15')
            self.assertEqual(pilot.email, 'jordan@example.com')
            name_change = ChangeLog.query.filter_by(
                table_name='pilot_profile', record_id=pilot.id, field='Full_Name',
            ).one()
            self.assertEqual((name_change.old_value, name_change.new_value), ('Alex Morgan', 'Jordan Pilot'))

    def test_pilot_profile_rejects_invalid_email(self):
        response = self.client.post('/pilot/edit', data={
            'full_name': 'Jordan Pilot', 'licence_number': 'AB-123', 'email': 'not-an-email',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Enter a valid email address.', response.data)

    def test_dotenv_settings_load_and_process_environment_takes_precedence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            dotenv_path = Path(temp_dir) / '.env'
            dotenv_path.write_text(
                'SMTP_HOST=dotenv.example.com\n'
                'SMTP_PORT=2525\n'
                'SMTP_USERNAME=dotenv-user\n'
                'SMTP_PASSWORD=dotenv-password\n'
                'SMTP_FROM_EMAIL=logbook@example.com\n'
                'SMTP_USE_TLS=false\n',
                encoding='utf-8',
            )
            with patch.dict(os.environ, {'SMTP_HOST': 'process.example.com'}, clear=True):
                with patch('app.DOTENV_PATH', dotenv_path):
                    dotenv_app = create_app({
                        'TESTING': True,
                        'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                    })

                self.assertEqual(dotenv_app.config['SMTP_HOST'], 'process.example.com')
                self.assertEqual(dotenv_app.config['SMTP_PORT'], 2525)
                self.assertEqual(dotenv_app.config['SMTP_USERNAME'], 'dotenv-user')
                self.assertEqual(dotenv_app.config['SMTP_PASSWORD'], 'dotenv-password')
                self.assertEqual(dotenv_app.config['SMTP_FROM_EMAIL'], 'logbook@example.com')
                self.assertFalse(dotenv_app.config['SMTP_USE_TLS'])

            with dotenv_app.app_context():
                db.session.remove()
                db.drop_all()
                db.engine.dispose()

    def test_invalid_pilot_medical_date_is_rejected(self):
        response = self.client.post('/pilot/edit', data={
            'full_name': 'Jordan Pilot', 'licence_number': 'AB-123', 'medical_date': 'not-a-date',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Enter a valid medical date', response.data)

    def test_type_rating_can_be_added_and_deleted(self):
        added = self.client.post('/pilot/rating/new', data={
            'aircraft_type': '  Beechcraft 1900  ', 'category': 'MEL', 'issued_date': '2024-06-01',
        })
        self.assertEqual(added.status_code, 302)
        with self.app.app_context():
            rating = TypeRating.query.filter_by(aircraft_type='Beechcraft 1900').one()
            rating_id = rating.id
            self.assertEqual(rating.category, 'MEL')
            self.assertEqual(rating.issued_date.isoformat(), '2024-06-01')
        page = self.client.get('/pilot')
        self.assertIn(b'Beechcraft 1900', page.data)
        deleted = self.client.post(f'/pilot/rating/{rating_id}/delete')
        self.assertEqual(deleted.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(db.session.get(TypeRating, rating_id))

    def test_hour_parser_normalizes_zero_and_rejects_non_finite_float(self):
        self.assertEqual(parse_hours('-0.0'), 0.0)
        self.assertEqual(parse_hours('1,25'), 1.25)
        with self.assertRaises(ValueError):
            parse_hours('1e10000')

    def test_blank_hours_default_to_zero_and_registration_is_uppercased(self):
        response = self.client.post('/flight/new', data={
            'date': '2025-03-01', 'aircraft_type': 'Test Type', 'registration': 'c-gabc',
            'departure': ' cyow ', 'arrival': 'cyul',
        })
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            flight = FlightLog.query.filter_by(aircraft_type='Test Type').one()
            self.assertEqual(flight.registration, 'C-GABC')
            self.assertEqual(flight.departure, 'CYOW')
            self.assertEqual(flight.arrival, 'CYUL')
            self.assertEqual(flight.total_time, 0.0)
            self.assertTrue(all(getattr(flight, field) == 0.0 for field in HOUR_FIELDS))
            self.assertEqual((flight.day_takeoffs, flight.day_landings, flight.night_takeoffs, flight.night_landings, flight.instrument_approaches), (0, 0, 0, 0, 0))
        logbook = self.client.get('/logbook')
        dashboard = self.client.get('/')
        self.assertIn(b'CYOW', logbook.data)
        self.assertIn(b'CYUL', logbook.data)
        self.assertIn('CYOW → CYUL'.encode(), dashboard.data)

    def test_negative_hours_are_rejected(self):
        response = self.client.post('/flight/new', data={
            'date': '2025-03-01', 'aircraft_type': 'Rejected', 'single_day_dual': '-0.1',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'must be a non-negative number', response.data)
        with self.app.app_context():
            self.assertEqual(FlightLog.query.filter_by(aircraft_type='Rejected').count(), 0)

    def test_role_and_currency_counts_are_validated_and_persisted(self):
        invalid = self.client.post('/flight/new', data={
            'date': '2025-03-01', 'aircraft_type': 'Invalid Counts', 'crew_role': 'Captain',
            'day_takeoffs': '-1', 'instrument_approaches': '1.5',
        })
        self.assertEqual(invalid.status_code, 400)
        valid = self.client.post('/flight/new', data={
            'date': '2025-03-01', 'aircraft_type': 'Currency Flight', 'crew_role': 'split',
            'single_day_pic': '1.2', 'ifr': '0.7', 'seaplane': '0.4',
            'day_takeoffs': '2', 'day_landings': '2',
            'night_takeoffs': '1', 'night_landings': '1', 'instrument_approaches': '3',
            'pic_us': '0.5',
        })
        self.assertEqual(valid.status_code, 302)
        with self.app.app_context():
            flight = FlightLog.query.filter_by(aircraft_type='Currency Flight').one()
            self.assertEqual(flight.crew_role, 'Split')
            self.assertEqual((flight.day_takeoffs, flight.day_landings, flight.night_takeoffs, flight.night_landings), (2, 2, 1, 1))
            self.assertEqual(flight.instrument_approaches, 3)
            self.assertEqual(flight.pic_us, 0.5)
        logbook = self.client.get('/logbook?per_page=all')
        self.assertIn(b'<th>Role</th>', logbook.data)
        self.assertIn(b'<th>IFR</th>', logbook.data)
        self.assertIn(b'<th>Float</th>', logbook.data)
        self.assertNotIn(b'<th>Sim</th>', logbook.data)
        self.assertIn(b'T/O', logbook.data)
        self.assertIn(b'<td class="hours">0.7</td><td class="hours">0.4</td>', logbook.data)

    def test_parse_count_rejects_negative_and_fractional_values(self):
        self.assertEqual(parse_count(' 3 '), 3)
        self.assertEqual(parse_count(''), 0)
        for value in ('-1', '1.5', 'many'):
            with self.assertRaises(ValueError):
                parse_count(value)

    def test_currency_uses_pf_windows_and_instrument_thresholds(self):
        today = date(2026, 12, 12)

        def flight(days_ago, role, **overrides):
            values = {
                'flight_date': today - timedelta(days=days_ago), 'crew_role': role,
                'is_pilot_flying': role in ('PF', 'Split'), 'day_pic': 0.0, 'night_pic': 0.0,
                'day_dual': 0.0, 'night_dual': 0.0, 'day_takeoffs': 0, 'day_landings': 0,
                'night_takeoffs': 0, 'night_landings': 0, 'ifr': 0.0, 'hood': 0.0,
                'simulator': 0.0, 'instrument_approaches': 0,
            }
            values.update(overrides)
            return SimpleNamespace(**values)

        flights = [flight(
            index, 'PF', day_takeoffs=1, day_landings=1, night_takeoffs=1, night_landings=1,
            ifr=1.0, instrument_approaches=1,
        ) for index in range(6)]
        flights.append(flight(10, '', day_pic=1.0, day_takeoffs=1, day_landings=1))
        flights.append(flight(2, 'PM', day_takeoffs=20, day_landings=20, ifr=10.0, instrument_approaches=20))
        flights.append(flight(190, 'PF', day_takeoffs=30, day_landings=30, ifr=20.0, instrument_approaches=30))

        currency = build_currency(flights, today)
        self.assertEqual((currency['day']['takeoffs'], currency['day']['landings']), (7, 7))
        self.assertEqual((currency['night']['takeoffs'], currency['night']['landings']), (6, 6))
        self.assertTrue(currency['day']['current'])
        self.assertTrue(currency['night']['current'])
        self.assertEqual(currency['instrument'], {'hours': 16.0, 'approaches': 6, 'current': True})

    def test_edit_and_delete_round_trip(self):
        with self.app.app_context():
            flight_id = FlightLog.query.first().id
        edit = self.client.post(f'/flight/{flight_id}/edit', data={
            'date': '2025-04-04', 'aircraft_type': 'Edited C172', 'registration': 'c-gnew',
            'single_day_pic': '2.5', 'crew_role': 'PF', 'day_takeoffs': '1', 'day_landings': '1',
        })
        self.assertEqual(edit.status_code, 302)
        with self.app.app_context():
            flight = db.session.get(FlightLog, flight_id)
            self.assertEqual(flight.aircraft_type, 'Edited C172')
            self.assertEqual(flight.registration, 'C-GNEW')
            self.assertAlmostEqual(flight.total_time, 2.5)
            self.assertEqual((flight.crew_role, flight.day_takeoffs, flight.day_landings), ('PF', 1, 1))
        deleted = self.client.post(f'/flight/{flight_id}/delete')
        self.assertEqual(deleted.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(db.session.get(FlightLog, flight_id))

    def test_csv_export_and_import_round_trip(self):
        exported = self.client.get('/export.csv')
        self.assertEqual(exported.status_code, 200)
        rows = list(csv.reader(io.StringIO(exported.get_data(as_text=True))))
        self.assertEqual(rows[0], list(CSV_COLUMNS))
        self.assertEqual(len(rows) - 1, 40)
        with self.app.app_context():
            export_entry = ChangeLog.query.filter_by(
                table_name='logbook', action='export', field='Format', new_value='CSV',
            ).one()
            self.assertEqual(export_entry.summary, 'Logbook CSV exported')
            db.session.query(FlightLog).delete()
            db.session.commit()
        imported = self.client.post('/import', data={
            'file': (io.BytesIO(exported.data), 'flight-logbook.csv'),
        }, content_type='multipart/form-data')
        self.assertEqual(imported.status_code, 302)
        with self.app.app_context():
            flights = FlightLog.query.all()
            self.assertEqual(len(flights), 40)
            self.assertAlmostEqual(sum(flight.total_time for flight in flights), 274.2, places=7)
            self.assertEqual(flights[0].departure, 'CYOW')
            self.assertEqual(flights[0].arrival, 'CYUL')

    def test_pdf_export_repeats_pilot_details_and_carries_page_totals(self):
        with self.app.app_context():
            pilot = Pilot.query.first()
            pilot.email = 'alex@example.com'
            db.session.commit()
        response = self.client.get('/export.pdf')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/pdf')
        self.assertIn('attachment; filename=transport-canada-logbook.pdf', response.headers['Content-Disposition'])
        self.assertTrue(response.data.startswith(b'%PDF-'))

        with self.app.app_context():
            pdf_export = ChangeLog.query.filter_by(
                table_name='logbook', action='export', field='Format', new_value='PDF',
            ).one()
            self.assertEqual(pdf_export.summary, 'Logbook PDF created and exported')
            pilot = Pilot.query.first()
            flights = FlightLog.query.order_by(FlightLog.flight_date, FlightLog.id).all()
            pages = build_pdf_pages(flights)
            self.assertGreater(len(pages), 1)
            self.assertEqual(sum(len(page['flights']) for page in pages), len(flights))
            previous_carry = {key: 0.0 for key, _ in pages[0]['carried_forward'].items()}
            for page in pages:
                for key, value in page['brought_forward'].items():
                    self.assertAlmostEqual(value, previous_carry[key])
                    self.assertAlmostEqual(
                        page['carried_forward'][key], value + page['page_totals'][key],
                    )
                previous_carry = page['carried_forward']
            self.assertAlmostEqual(pages[-1]['carried_forward']['total_time'], 274.2)
            self.assertAlmostEqual(pages[-1]['carried_forward']['day_pic'], sum(flight.day_pic for flight in flights))
            self.assertAlmostEqual(pages[-1]['carried_forward']['seaplane'], sum(flight.seaplane for flight in flights))

        self.assertGreaterEqual(response.data.count(b'Alex Morgan'), len(pages))
        self.assertGreaterEqual(response.data.count(b'alex@example.com'), len(pages))
        self.assertGreaterEqual(response.data.count(b'PILOT-0001'), len(pages))
        self.assertIn(b'Seaplane /', response.data)
        self.assertIn(b'Float', response.data)
        for label in (b'Brought forward', b'Page totals', b'Carried forward', b"Pilot's certification signature"):
            self.assertIn(label, response.data)

    def test_email_logbook_sends_pdf_and_audits_creation_and_delivery(self):
        with self.app.app_context():
            pilot = Pilot.query.first()
            pilot.email = 'owner@example.com'
            db.session.commit()
        self.app.config.update(
            SMTP_HOST='smtp.example.com', SMTP_PORT=2525, SMTP_USERNAME='flightlog',
            SMTP_PASSWORD='test-secret', SMTP_FROM_EMAIL='logbook@example.com', SMTP_USE_TLS=False,
        )

        form = self.client.get('/logbook/email')
        self.assertEqual(form.status_code, 200)
        self.assertIn(b'value="owner@example.com"', form.data)
        with patch('app.smtplib.SMTP') as smtp_factory:
            response = self.client.post('/logbook/email', data={'recipient': 'recipient@example.com'})

        self.assertEqual(response.status_code, 302)
        smtp_factory.assert_called_once_with('smtp.example.com', 2525, timeout=15)
        smtp = smtp_factory.return_value.__enter__.return_value
        smtp.login.assert_called_once_with('flightlog', 'test-secret')
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message['To'], 'recipient@example.com')
        self.assertTrue(any(part.get_content_type() == 'application/pdf' for part in message.iter_attachments()))
        with self.app.app_context():
            activity = ChangeLog.query.filter_by(table_name='logbook').order_by(ChangeLog.id).all()
            self.assertEqual(
                [(entry.action, entry.field, entry.new_value) for entry in activity],
                [('export', 'Format', 'PDF'), ('email', 'Recipient', 'recipient@example.com')],
            )
            self.assertEqual(activity[0].summary, 'Logbook PDF created for email')
            self.assertEqual(activity[1].summary, 'Logbook emailed to recipient@example.com')

    def test_email_logbook_rejects_invalid_recipient_without_audit_entry(self):
        response = self.client.post('/logbook/email', data={'recipient': 'not-an-email'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Enter a valid recipient email address.', response.data)
        with self.app.app_context():
            self.assertEqual(ChangeLog.query.filter_by(table_name='logbook').count(), 0)

    def test_csv_import_accepts_headers_without_airports(self):
        old_csv = 'Date,Type,Remarks\n2025-02-01,C172,ILS 24R practice\n'
        response = self.client.post('/import', data={
            'file': (io.BytesIO(old_csv.encode()), 'older-logbook.csv'),
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            flight = FlightLog.query.filter_by(aircraft_type='C172').order_by(FlightLog.id.desc()).first()
            self.assertEqual(flight.departure, '')
            self.assertEqual(flight.arrival, '')
            self.assertEqual(flight.remarks, 'ILS 24R practice')

    def test_csv_import_maps_legacy_pf_pm_hour_headers(self):
        old_csv = (
            'Date,Type,Single_Day_Pilot_Flying,Singel_Day_Pilot_Monitory,Single_Night_Pilot_Flying,Single_Night_Pilot_Monitory\n'
            '2025-02-01,C172,1.5,0.5,0.2,0.3\n'
        )
        response = self.client.post('/import', data={
            'file': (io.BytesIO(old_csv.encode()), 'legacy-roles.csv'),
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            flight = FlightLog.query.filter_by(aircraft_type='C172').order_by(FlightLog.id.desc()).first()
            self.assertEqual((flight.single_day_pic, flight.single_day_co_pilot), (1.5, 0.5))
            self.assertEqual((flight.single_night_pic, flight.single_night_co_pilot), (0.2, 0.3))

    def test_existing_database_migrates_route_out_of_remarks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = f'{temp_dir}/legacy.db'
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    'CREATE TABLE flight_logs (id INTEGER PRIMARY KEY, "Date" DATE NOT NULL, "Remarks" TEXT NOT NULL DEFAULT "", '
                    '"Single_Day_Pilot_Flying" FLOAT NOT NULL DEFAULT 0, "Singel_Day_Pilot_Monitory" FLOAT NOT NULL DEFAULT 0)'
                )
                connection.execute(
                    'INSERT INTO flight_logs ("Date", "Remarks", "Single_Day_Pilot_Flying", "Singel_Day_Pilot_Monitory") VALUES (?, ?, ?, ?)',
                    ('2024-01-01', 'cyow → cyul', 1.5, 0.5),
                )
                connection.execute(
                    'INSERT INTO flight_logs ("Date", "Remarks", "Single_Day_Pilot_Flying", "Singel_Day_Pilot_Monitory") VALUES (?, ?, ?, ?)',
                    ('2024-01-02', 'ILS 24R practice', 2.0, 0.25),
                )
            connection.close()

            legacy_app = create_app({
                'TESTING': True,
                'SQLALCHEMY_DATABASE_URI': f'sqlite:///{database_path}',
            })
            with legacy_app.app_context():
                with db.engine.connect() as connection:
                    rows = connection.exec_driver_sql(
                        'SELECT "Departure", "Arrival", "Remarks", "Single_Day_PIC", "Single_Day_Co_Pilot" FROM flight_logs ORDER BY id'
                    ).all()
                self.assertEqual(rows[0], ('CYOW', 'CYUL', '', 1.5, 0.5))
                self.assertEqual(rows[1], ('', '', 'ILS 24R practice', 2.0, 0.25))
                with db.engine.connect() as connection:
                    column_names = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(flight_logs)').all()}
                    migrated_timestamps = connection.exec_driver_sql(
                        'SELECT "Created_At", "Updated_At" FROM flight_logs ORDER BY id'
                    ).all()
                self.assertNotIn('Single_Day_Pilot_Flying', column_names)
                self.assertIn('Crew_Role', column_names)
                self.assertIn('Instrument_Approaches', column_names)
                self.assertIn('Created_At', column_names)
                self.assertIn('Updated_At', column_names)
                self.assertTrue(all(datetime.fromisoformat(value[0]) for value in migrated_timestamps))
                self.assertTrue(all(datetime.fromisoformat(value[1]) for value in migrated_timestamps))
                db.engine.dispose()


if __name__ == '__main__':
    unittest.main()