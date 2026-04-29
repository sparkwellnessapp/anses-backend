"""ORM models for the ANSES Public Certificate Distribution System.

Importing this module registers all models against `Base.metadata`, which
is what Alembic's autogenerate reads. Always import from `app.models`
(not `app.models.semester` directly) in application code, so a single
import brings the full model graph into scope.
"""

from app.models.base import Base
from app.models.import_job import ImportJob, ImportJobMode, ImportJobStatus
from app.models.public_certificate import CertificateSource, PublicCertificate
from app.models.semester import Semester, SemesterStatus
from app.models.sign_job import SignJob, SignJobMode
from app.models.signature import Signature

__all__ = [
    "Base",
    "Semester",
    "SemesterStatus",
    "PublicCertificate",
    "CertificateSource",
    "ImportJob",
    "ImportJobStatus",
    "ImportJobMode",
    "Signature",
    "SignJob",
    "SignJobMode",
]
