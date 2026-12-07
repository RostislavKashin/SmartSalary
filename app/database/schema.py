from sqlalchemy import (
    Boolean, Column, Date, DateTime, ForeignKey, Integer, JSON, MetaData,
    String, Table, UniqueConstraint,
)

metadata = MetaData()


def table(name, *columns):
    return Table(name, metadata, Column("id", Integer, primary_key=True), *columns)


def ref(name, target, nullable=False):
    return Column(name, ForeignKey(f"{target}.id"), nullable=nullable, index=True)


trainers = table("trainers", Column("name", String, nullable=False),
                 Column("key", String, unique=True, nullable=False),
                 Column("role", String, nullable=False), Column("active", Boolean, nullable=False),
                 Column("sunday_enabled", Boolean, nullable=False), Column("sunday_rate", String),
                 ref("merged_into", "trainers", True))
clients = table("clients", Column("name", String, nullable=False), Column("key", String, unique=True))
trainer_clients = table("trainer_clients", ref("trainer_id", "trainers"), ref("client_id", "clients"),
                        UniqueConstraint("trainer_id", "client_id"))
trainer_rates = table("trainer_rates", ref("trainer_id", "trainers"), Column("effective", Date, nullable=False),
                      Column("rate", String, nullable=False), UniqueConstraint("trainer_id", "effective"))
client_rates = table("client_rates", ref("pair_id", "trainer_clients"), Column("effective", Date, nullable=False),
                     Column("rate", String), UniqueConstraint("pair_id", "effective"))
import_batches = table("import_batches", Column("created", DateTime, nullable=False), Column("summary", JSON))
imported_files = table("imported_files", ref("batch_id", "import_batches"), Column("digest", String, unique=True),
                       Column("name", String, nullable=False), Column("formed_at", DateTime), Column("deleted_at", DateTime))
visits = table("visits", ref("trainer_id", "trainers"), ref("pair_id", "trainer_clients", True),
               ref("file_id", "imported_files"), Column("when", DateTime, nullable=False, index=True),
               Column("fingerprint", String, nullable=False, unique=True), Column("identity", String, index=True),
               Column("location", String), Column("description", String), Column("kind", String),
               Column("personal", Boolean, nullable=False), Column("amount", Integer),
               Column("source_rate", String), Column("source_pay", Integer, nullable=False),
               Column("manual_pay", Integer), Column("comment", String),
               Column("source_attendance", Integer), Column("manual_attendance", Integer))
payroll_periods = table("payroll_periods", Column("start", Date, nullable=False), Column("end", Date, nullable=False),
                        Column("status", String, nullable=False), UniqueConstraint("start", "end"))
payroll_snapshots = table("payroll_snapshots", ref("period_id", "payroll_periods"),
                          Column("created", DateTime, nullable=False), Column("payload", JSON, nullable=False))
payroll_records = table("payroll_records", ref("snapshot_id", "payroll_snapshots"), ref("trainer_id", "trainers"),
                        Column("total", Integer, nullable=False))
payroll_items = table("payroll_items", ref("record_id", "payroll_records"), ref("visit_id", "visits"),
                      Column("payload", JSON, nullable=False))
approved_visits = table("approved_visits", ref("period_id", "payroll_periods"), ref("visit_id", "visits"),
                        UniqueConstraint("visit_id"))
adjustments = table("adjustments", ref("trainer_id", "trainers"), Column("day", Date, nullable=False, index=True),
                    Column("kind", String), Column("amount", Integer), Column("reason", String), Column("comment", String))
exported_reports = table("exported_reports", ref("period_id", "payroll_periods", True),
                         Column("created", DateTime), Column("path", String))
settings = table("settings", Column("key", String, unique=True), Column("value", JSON))
audit_logs = table("audit_logs", Column("created", DateTime), Column("action", String), Column("details", JSON))
group_rates = table("group_rates", Column("trainer_id", Integer, nullable=False),
                    Column("kind", String, nullable=False), Column("amount", Integer, nullable=False),
                    UniqueConstraint("trainer_id", "kind"))
import_reviews = table("import_reviews", ref("file_id", "imported_files"), ref("trainer_id", "trainers"),
                       ref("visit_id", "visits", True), Column("payload", JSON, nullable=False),
                       Column("status", String, nullable=False))

visit_revisions = table("visit_revisions", ref("visit_id", "visits"), ref("file_id", "imported_files"),
                        Column("replaced_at", DateTime, nullable=False), Column("payload", JSON, nullable=False))
