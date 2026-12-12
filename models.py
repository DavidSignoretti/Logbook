import json
from datetime import date, datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, String, Text, event, inspect
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship
from sqlalchemy.orm.attributes import get_history
from sqlalchemy.types import TypeDecorator


db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc)


class UtcDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column('Created_At', UtcDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        'Updated_At', UtcDateTime(), nullable=False, default=utcnow, onupdate=utcnow,
    )

HOUR_FIELDS = (
    'single_day_dual', 'single_day_pic', 'single_day_co_pilot',
    'single_night_dual', 'single_night_pic', 'single_night_co_pilot',
    'multi_day_dual', 'multi_day_pic', 'multi_day_co_pilot',
    'multi_night_dual', 'multi_night_pic', 'multi_night_co_pilot',
    'seaplane', 'cross_country', 'ifr', 'hood', 'simulator', 'pic_us',
)
HOUR_FIELD_LABELS = {
    'single_day_dual': 'Single Day Dual', 'single_day_pic': 'Single Day PIC',
    'single_day_co_pilot': 'Single Day Co-Pilot', 'single_night_dual': 'Single Night Dual',
    'single_night_pic': 'Single Night PIC', 'single_night_co_pilot': 'Single Night Co-Pilot',
    'multi_day_dual': 'Multi Day Dual', 'multi_day_pic': 'Multi Day PIC',
    'multi_day_co_pilot': 'Multi Day Co-Pilot', 'multi_night_dual': 'Multi Night Dual',
    'multi_night_pic': 'Multi Night PIC', 'multi_night_co_pilot': 'Multi Night Co-Pilot',
    'seaplane': 'Seaplane', 'cross_country': 'Cross Country', 'ifr': 'IFR', 'hood': 'Hood',
    'simulator': 'Simulator', 'pic_us': 'PIC Under Supervision',
}


class FlightLog(TimestampMixin, db.Model):
    __tablename__ = 'flight_logs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    flight_date: Mapped[date] = mapped_column('Date', Date, nullable=False, index=True)
    aircraft_type: Mapped[str] = mapped_column('Type', String(80), nullable=False, default='', index=True)
    registration: Mapped[str] = mapped_column('Registration', String(32), nullable=False, default='')
    departure: Mapped[str] = mapped_column('Departure', String(8), nullable=False, default='')
    arrival: Mapped[str] = mapped_column('Arrival', String(8), nullable=False, default='')
    first_pilot: Mapped[str] = mapped_column('1st_Pilot', String(120), nullable=False, default='')
    second_pilot: Mapped[str] = mapped_column('2nd_Pilot', String(120), nullable=False, default='')

    single_day_dual: Mapped[float] = mapped_column('Single_Day_Dual', Float, nullable=False, default=0.0)
    single_day_pic: Mapped[float] = mapped_column('Single_Day_PIC', Float, nullable=False, default=0.0)
    single_day_co_pilot: Mapped[float] = mapped_column('Single_Day_Co_Pilot', Float, nullable=False, default=0.0)
    single_night_dual: Mapped[float] = mapped_column('Single_Night_Dual', Float, nullable=False, default=0.0)
    single_night_pic: Mapped[float] = mapped_column('Single_Night_PIC', Float, nullable=False, default=0.0)
    single_night_co_pilot: Mapped[float] = mapped_column('Single_Night_Co_Pilot', Float, nullable=False, default=0.0)
    multi_day_dual: Mapped[float] = mapped_column('Multi_Day_Dual', Float, nullable=False, default=0.0)
    multi_day_pic: Mapped[float] = mapped_column('Multi_Day_PIC', Float, nullable=False, default=0.0)
    multi_day_co_pilot: Mapped[float] = mapped_column('Multi_Day_Co_Pilot', Float, nullable=False, default=0.0)
    multi_night_dual: Mapped[float] = mapped_column('Multi_Night_Dual', Float, nullable=False, default=0.0)
    multi_night_pic: Mapped[float] = mapped_column('Multi_Night_PIC', Float, nullable=False, default=0.0)
    multi_night_co_pilot: Mapped[float] = mapped_column('Multi_Night_Co_Pilot', Float, nullable=False, default=0.0)

    seaplane: Mapped[float] = mapped_column('Seaplane', Float, nullable=False, default=0.0)
    cross_country: Mapped[float] = mapped_column('Cross_Country', Float, nullable=False, default=0.0)
    ifr: Mapped[float] = mapped_column('IFR', Float, nullable=False, default=0.0)
    hood: Mapped[float] = mapped_column('Hood', Float, nullable=False, default=0.0)
    simulator: Mapped[float] = mapped_column('Simulator', Float, nullable=False, default=0.0)
    pic_us: Mapped[float] = mapped_column('PIC_Under_Supervision', Float, nullable=False, default=0.0)
    crew_role: Mapped[str] = mapped_column('Crew_Role', String(8), nullable=False, default='')
    day_takeoffs: Mapped[int] = mapped_column('Day_Takeoffs', Integer, nullable=False, default=0)
    day_landings: Mapped[int] = mapped_column('Day_Landings', Integer, nullable=False, default=0)
    night_takeoffs: Mapped[int] = mapped_column('Night_Takeoffs', Integer, nullable=False, default=0)
    night_landings: Mapped[int] = mapped_column('Night_Landings', Integer, nullable=False, default=0)
    instrument_approaches: Mapped[int] = mapped_column('Instrument_Approaches', Integer, nullable=False, default=0)
    remarks: Mapped[str] = mapped_column('Remarks', Text, nullable=False, default='')

    @property
    def day_dual(self):
        return self.single_day_dual + self.multi_day_dual

    @property
    def day_pic(self):
        return self.single_day_pic + self.multi_day_pic

    @property
    def day_co_pilot(self):
        return self.single_day_co_pilot + self.multi_day_co_pilot

    @property
    def night_dual(self):
        return self.single_night_dual + self.multi_night_dual

    @property
    def night_pic(self):
        return self.single_night_pic + self.multi_night_pic

    @property
    def night_co_pilot(self):
        return self.single_night_co_pilot + self.multi_night_co_pilot

    @property
    def co_pilot_time(self):
        return self.day_co_pilot + self.night_co_pilot

    @property
    def is_pilot_flying(self):
        return self.crew_role in ('PF', 'Split')

    @property
    def total_time(self):
        return sum(getattr(self, field) for field in HOUR_FIELDS[:12])

    @property
    def route(self):
        return ' → '.join(value for value in (self.departure, self.arrival) if value)

    @property
    def audit_label(self):
        return ' · '.join(value for value in (self.flight_date.isoformat(), self.aircraft_type, self.registration) if value)


class Pilot(TimestampMixin, db.Model):
    __tablename__ = 'pilot_profile'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column('Full_Name', String(120), nullable=False, default='')
    licence_number: Mapped[str] = mapped_column('Licence_Number', String(80), nullable=False, default='')
    licence_type: Mapped[str] = mapped_column('Licence_Type', String(80), nullable=False, default='')
    medical_class: Mapped[str] = mapped_column('Medical_Class', String(40), nullable=False, default='')
    medical_date: Mapped[date | None] = mapped_column('Medical_Date', Date, nullable=True)
    email: Mapped[str] = mapped_column('Email', String(160), nullable=False, default='')
    phone: Mapped[str] = mapped_column('Phone', String(40), nullable=False, default='')
    notes: Mapped[str] = mapped_column('Notes', Text, nullable=False, default='')
    type_ratings: Mapped[list['TypeRating']] = relationship(
        back_populates='pilot', cascade='all, delete-orphan', order_by='TypeRating.aircraft_type'
    )

    @property
    def medical_days_remaining(self):
        return (self.medical_date - date.today()).days if self.medical_date else None

    @property
    def medical_status(self):
        days_remaining = self.medical_days_remaining
        if days_remaining is None:
            return 'unknown'
        if days_remaining < 0:
            return 'expired'
        if days_remaining <= 60:
            return 'expiring'
        return 'valid'

    @property
    def audit_label(self):
        return ' · '.join(value for value in (self.full_name, self.licence_number) if value) or f'Pilot #{self.id}'


class TypeRating(TimestampMixin, db.Model):
    __tablename__ = 'type_ratings'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pilot_id: Mapped[int] = mapped_column(ForeignKey('pilot_profile.id'), nullable=False, index=True)
    aircraft_type: Mapped[str] = mapped_column('Aircraft_Type', String(80), nullable=False)
    category: Mapped[str] = mapped_column('Category', String(80), nullable=False, default='')
    issued_date: Mapped[date | None] = mapped_column('Issued_Date', Date, nullable=True)
    notes: Mapped[str] = mapped_column('Notes', Text, nullable=False, default='')
    pilot: Mapped[Pilot] = relationship(back_populates='type_ratings')

    @property
    def audit_label(self):
        return ' · '.join(value for value in (self.aircraft_type, self.category) if value)


class ChangeLog(TimestampMixin, db.Model):
    __tablename__ = 'change_log'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    table_name: Mapped[str] = mapped_column('Table_Name', String(80), nullable=False, index=True)
    record_id: Mapped[int] = mapped_column('Record_Id', Integer, nullable=False, index=True)
    action: Mapped[str] = mapped_column('Action', String(16), nullable=False)
    field: Mapped[str] = mapped_column('Field', String(120), nullable=False, default='')
    old_value: Mapped[str] = mapped_column('Old_Value', Text, nullable=False, default='')
    new_value: Mapped[str] = mapped_column('New_Value', Text, nullable=False, default='')
    summary: Mapped[str] = mapped_column('Summary', String(320), nullable=False, default='')


class ImmutableChangeLogError(RuntimeError):
    pass


AUDITED_MODELS = (FlightLog, Pilot, TypeRating)


def _format_audit_value(value):
    if value is None:
        return ''
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _audit_summary(instance):
    return f'{instance.__tablename__} #{instance.id}: {instance.audit_label}'


def _record_change(session, instance, action, field='', old_value='', new_value=''):
    session.add(ChangeLog(
        table_name=instance.__tablename__, record_id=instance.id, action=action, field=field,
        old_value=old_value, new_value=new_value, summary=_audit_summary(instance),
    ))


@event.listens_for(Session, 'before_flush')
def _audit_record_changes(session, flush_context, instances):
    for instance in tuple(session.dirty):
        if not isinstance(instance, AUDITED_MODELS) or not session.is_modified(instance, include_collections=False):
            continue
        mapper = inspect(instance).mapper
        for attribute in mapper.column_attrs:
            if attribute.key in ('id', 'created_at', 'updated_at'):
                continue
            history = get_history(instance, attribute.key)
            if not history.has_changes():
                continue
            column_name = attribute.columns[0].name
            _record_change(
                session, instance, 'update', column_name,
                _format_audit_value(history.deleted[0] if history.deleted else None),
                _format_audit_value(history.added[0] if history.added else getattr(instance, attribute.key)),
            )

    for instance in tuple(session.deleted):
        if not isinstance(instance, AUDITED_MODELS):
            continue
        mapper = inspect(instance).mapper
        snapshot = {
            attribute.columns[0].name: _format_audit_value(getattr(instance, attribute.key))
            for attribute in mapper.column_attrs
            if attribute.key not in ('id', 'created_at', 'updated_at')
        }
        _record_change(session, instance, 'delete', 'Record', json.dumps(snapshot, sort_keys=True), '')


@event.listens_for(ChangeLog, 'before_update')
def _prevent_change_log_update(mapper, connection, target):
    raise ImmutableChangeLogError('Change log entries are immutable.')


@event.listens_for(ChangeLog, 'before_delete')
def _prevent_change_log_delete(mapper, connection, target):
    raise ImmutableChangeLogError('Change log entries are immutable.')