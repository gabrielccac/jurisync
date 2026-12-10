"""PJe draft preparation (petição inicial) through the portal's JSF forms, for any JSF PJe portal.

``PjeFilingAdapter`` plugs the draft steps into the filing core's runner; ``run_stage`` runs the same adapter for the
local tools and the command line. There is deliberately no protocol submission here: the draft stops in Não
Protocolados for the lawyer to review and file.
"""

from jurisync.connectors.pje.filing.adapter import Inspection, PjeFilingAdapter, StoredArtifacts
from jurisync.connectors.pje.filing.handoff import ReviewSession, check_identity, handoff_portal, review_session
from jurisync.connectors.pje.filing.names import same_name, upload_name
from jurisync.connectors.pje.filing.payload import payload_portal, plan_from_payload, validate_fill_payload
from jurisync.connectors.pje.filing.plan import PHASES, DraftPlan, from_spec
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile, has_profile, profile_for, supported_portals
from jurisync.connectors.pje.filing.run import (
    DEFAULT_PORTAL,
    RUNLESS_STAGES,
    STAGES,
    WRITE_PORTALS,
    WRITE_STAGES,
    fresh_opener,
    main,
    preflight,
    run_stage,
    validate_local_request,
)
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.filing.transport import DraftRef, PjeTransport

__all__ = [
    "DEFAULT_PORTAL",
    "PHASES",
    "RUNLESS_STAGES",
    "STAGES",
    "WRITE_PORTALS",
    "WRITE_STAGES",
    "DraftPlan",
    "DraftRef",
    "Inspection",
    "PjeFilingAdapter",
    "PjeFilingProfile",
    "PjeTransport",
    "ReviewSession",
    "StepTimeline",
    "StoredArtifacts",
    "check_identity",
    "fresh_opener",
    "from_spec",
    "handoff_portal",
    "has_profile",
    "main",
    "payload_portal",
    "plan_from_payload",
    "preflight",
    "validate_local_request",
    "profile_for",
    "review_session",
    "run_stage",
    "same_name",
    "supported_portals",
    "upload_name",
    "validate_fill_payload",
]
