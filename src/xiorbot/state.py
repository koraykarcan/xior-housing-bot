"""Atomic per-property state persistence and delivery tracking."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from xiorbot.config import atomic_write_json, default_data_dir, property_key

logger = logging.getLogger("xiorbot.state")


@dataclass(frozen=True)
class Room:
    """A single available room parsed from a Xior RentCafe portal."""

    apartment: str
    sqm: str = ""
    rent: str = ""
    date_available: str = ""
    restrictions: str = ""
    available_from: str = ""
    available_to: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Room:
        return cls(
            apartment=str(data.get("apartment", "") or "").strip(),
            sqm=str(data.get("sqm", "") or "").strip(),
            rent=str(data.get("rent", "") or "").strip(),
            date_available=str(data.get("date_available", "") or "").strip(),
            restrictions=str(data.get("restrictions", "") or "").strip(),
            available_from=str(data.get("available_from", "") or "").strip(),
            available_to=str(data.get("available_to", "") or "").strip(),
        )


def rooms_signature(rooms: list[Room]) -> str:
    """Return a deterministic signature for a list of rooms."""
    if not rooms:
        return ""
    parts = [
        f"{r.apartment}|{r.rent}|{r.date_available}|{r.sqm}|{r.restrictions}"
        for r in sorted(
            rooms,
            key=lambda item: (item.apartment, item.rent, item.date_available),
        )
    ]
    return ";".join(parts)


@dataclass
class PropertyState:
    """Persisted state for a single monitored Xior property."""

    property_name: str
    normalized_url: str
    initialized: bool = False
    seen_rooms: list[Room] = field(default_factory=list)
    seen_signature: str = ""
    # Tracks which recipients already received the latest pending/seen signature
    # so retries after partial failure never resend duplicates.
    last_notified_signature: str = ""
    delivered_recipients: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "property_name": self.property_name,
            "normalized_url": self.normalized_url,
            "initialized": self.initialized,
            "seen_rooms": [r.to_dict() for r in self.seen_rooms],
            "seen_signature": self.seen_signature,
            "last_notified_signature": self.last_notified_signature,
            "delivered_recipients": list(self.delivered_recipients),
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        property_name: str,
        normalized_url: str,
    ) -> PropertyState:
        raw_rooms = data.get("seen_rooms") or []
        rooms = [Room.from_dict(r) for r in raw_rooms if isinstance(r, dict)]
        sig = str(data.get("seen_signature", "") or "")
        if not sig and rooms:
            sig = rooms_signature(rooms)
        delivered = [
            str(cid).strip()
            for cid in (data.get("delivered_recipients") or [])
            if str(cid).strip()
        ]
        return cls(
            property_name=property_name,
            normalized_url=normalized_url,
            initialized=bool(data.get("initialized", False)),
            seen_rooms=rooms,
            seen_signature=sig,
            last_notified_signature=str(data.get("last_notified_signature", "") or ""),
            delivered_recipients=delivered,
        )


class StateStore:
    """Manages per-property state JSON files keyed by URL hash."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = state_dir or (default_data_dir() / "state")

    def path_for(self, normalized_url: str) -> Path:
        return self.state_dir / f"state_{property_key(normalized_url)}.json"

    def load(self, property_name: str, normalized_url: str) -> PropertyState:
        path = self.path_for(normalized_url)
        if not path.exists():
            return PropertyState(
                property_name=property_name,
                normalized_url=normalized_url,
                initialized=False,
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return PropertyState.from_dict(
                    raw,
                    property_name=property_name,
                    normalized_url=normalized_url,
                )
        except Exception as exc:
            logger.warning("Could not load state for %s (%s): %s", property_name, path.name, exc)
        return PropertyState(
            property_name=property_name,
            normalized_url=normalized_url,
            initialized=False,
        )

    def save(self, state: PropertyState) -> Path:
        path = self.path_for(state.normalized_url)
        atomic_write_json(path, state.to_dict())
        return path

    def record_baseline(
        self,
        state: PropertyState,
        rooms: list[Room],
    ) -> PropertyState:
        """Record the initial baseline without sending room-change notifications."""
        sig = rooms_signature(rooms)
        state.initialized = True
        state.seen_rooms = list(rooms)
        state.seen_signature = sig
        state.last_notified_signature = sig
        state.delivered_recipients = []
        self.save(state)
        return state

    def pending_recipients_for_change(
        self,
        state: PropertyState,
        rooms: list[Room],
        recipients: list[str],
    ) -> tuple[bool, list[str]]:
        """Determine whether *rooms* represent an undelivered change and who still needs it.

        Returns ``(needs_delivery, target_recipients)``:
          - If ``rooms`` matches ``state.seen_signature`` and every current recipient
            already received it (or it was the baseline), returns ``(False, [])``.
          - If ``rooms`` differs from ``state.seen_signature``, returns ``(True, remaining)``
            where ``remaining`` excludes any recipient that already received this exact
            signature during a previous partial delivery attempt.
          - If ``rooms`` matches ``state.seen_signature`` AND ``last_notified_signature``
            was partially delivered earlier (``delivered_recipients`` non-empty and some
            recipients are still missing), returns ``(True, missing_recipients)`` so
            recipients who already got it are never messaged twice.
        """
        new_sig = rooms_signature(rooms)
        if not state.initialized:
            return False, []

        if new_sig != state.seen_signature:
            if state.last_notified_signature == new_sig:
                already = set(state.delivered_recipients)
            else:
                already = set()
            remaining = [cid for cid in recipients if cid not in already]
            return (bool(remaining), remaining)

        # Signature already marked seen: check if a previous partial delivery still has
        # recipients who haven't received this alert yet.
        if state.last_notified_signature == new_sig and state.delivered_recipients:
            already = set(state.delivered_recipients)
            remaining = [cid for cid in recipients if cid not in already]
            if remaining:
                return True, remaining

        return False, []

    def record_delivery_attempt(
        self,
        state: PropertyState,
        rooms: list[Room],
        succeeded_recipients: list[str],
        all_recipients: list[str],
    ) -> bool:
        """Persist delivery results.

        An item counts as seen ONLY after delivery succeeded for at least one
        recipient. Recipients who already received the alert are recorded so
        they will never be sent a duplicate.

        Returns True if the state is now marked seen for *rooms*.
        """
        new_sig = rooms_signature(rooms)
        if state.last_notified_signature != new_sig:
            delivered: list[str] = []
        else:
            delivered = list(state.delivered_recipients)

        for cid in succeeded_recipients:
            if cid and cid not in delivered:
                delivered.append(cid)

        if not delivered:
            # Delivery failed for everyone — do NOT mark as seen so next cycle retries.
            return False

        # Delivery succeeded for at least one recipient: mark as seen.
        state.seen_rooms = list(rooms)
        state.seen_signature = new_sig
        state.last_notified_signature = new_sig
        if set(all_recipients).issubset(set(delivered)):
            # Everyone received it; clear partial-delivery tracker.
            state.delivered_recipients = []
        else:
            state.delivered_recipients = delivered

        self.save(state)
        return True
