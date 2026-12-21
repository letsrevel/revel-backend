# src/events/management/commands/demo_persona_helpers/__init__.py
"""One demo organization per sales persona, seeded by ``bootstrap_demo_personas``."""

from .base import Persona, owner_email
from .community import COMMUNITY_PERSONAS
from .stages import STAGE_PERSONAS

PERSONAS: tuple[Persona, ...] = COMMUNITY_PERSONAS + STAGE_PERSONAS

__all__ = ["PERSONAS", "Persona", "owner_email"]
