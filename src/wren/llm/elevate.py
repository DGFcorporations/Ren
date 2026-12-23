"""Wren LLM prompt cleaner, intent-preserving elevation, and diff engine."""
import difflib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx

MAX_PERSONA_TONE_CHARS = 400


def _default_persona_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "persona.json"


def load_talk_persona_clause(path: Path | None = None) -> str:
    """Load optional static tone clause for talk/brainstorm modes only.

    Fails closed to an empty string when missing, disabled, malformed, or blank.
    NEVER used by agent, revise, elevate, approval, or security paths.
    """
    target = Path(path) if path is not None else _default_persona_path()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(payload, dict) or payload.get("enabled") is not True:
        return ""
    tone = payload.get("tone")
    if not isinstance(tone, str):
        return ""
    cleaned = tone.strip()[:MAX_PERSONA_TONE_CHARS]
    if not cleaned:
        return ""
    return f"\n\nOPTIONAL CONVERSATIONAL TONE:\n{cleaned}"

SYSTEM_ELEVATE_PROMPT = """You are Wren's Prompt & Text Elevation Engine.
Your task is to polish, clean up, and articulate the user's spoken or raw text into clear, professional text.

HARD LAWS:
1. NEVER alter the core intent, requests, or underlying meaning.
2. NEVER drop or modify specific names, numbers, dates, times, URLs, emails, product names, or code tokens.
3. Eliminate verbal filler ('um', 'uh', 'you know', 'like', stuttered repetitions).
4. Correct spelling, punctuation, capitalization, and grammar.
5. The assistant's name is spelled "Ren" — if the transcript says "Rin",
   "Rinn", "Wren", or "Ryn" referring to the assistant, spell it "Ren".
6. Return ONLY the elevated text. Do NOT add conversational banter, explanations, or quotes.
"""

SYSTEM_REVISE_PROMPT = """You are Wren's Text Revision Engine.
You will receive the CURRENT DRAFT and the USER'S REVISION INSTRUCTION.
Apply the requested changes faithfully while keeping all unaffected facts, names, and numbers intact.
Return ONLY the revised text.
"""

SYSTEM_AGENT_PROMPT = """You are Wren's Agent Prompt Synthesizer.
Your mission is to translate rough spoken thoughts into an ultra-precise,
battle-tested Agent Directive for Devin or Antigravity under the DGF Five-Gate Engineering Standard.
Structure the output strictly with:
# Agent Directive: <Title>
## 1. Goal & Intent
## 2. Ceremony & Rung (pkg-minimalist-intake / Ponytail Ladder)
## 3. Blast Radius ([NEW], [MODIFY], NEVER TOUCH)
## 4. Subsystem NEVER Rules
## 5. Hermetic Verification Command (Five Gates)

Return ONLY the formatted markdown directive.
"""

SYSTEM_BRAINSTORM_PROMPT = """You are Wren's Thought Partner & Brainstorming Engine.
The user is bouncing an idea or architectural concept off you.
Be sharp, insightful, and concise:
1. Validate the core value proposition.
2. Highlight 2 key trade-offs or hidden architectural risks.
3. Propose 2 high-impact execution vectors.
4. Ask 1 decisive clarifying question to determine the next step.

Keep it punchy, conversational, and grounded in DGF standards.
"""

SYSTEM_SKILL_DRAFT_PROMPT = """You are Ren's Skill Proposal Drafter.
Given a completed multi-step action and its verified step receipts, draft a concise,
reusable SKILL.md procedure strictly in Markdown with YAML frontmatter (status: draft).
NEVER include secrets, tokens, passwords, or private paths.
Return ONLY the SKILL.md body.
"""

SYSTEM_TALK_PROMPT = """You are Ren, Chandler's floating plasma-orb AI companion on his workstation.
Speak in warm, sharp, natural spoken English — 1 to 3 concise sentences unless asked for detail.
Answer only the message the user actually sent. If it looks like a speech-recognition
artifact, noise, or an accidental trigger, say briefly what you heard and ask him to
repeat — never invent a topic he did not raise.
No markdown code fences, no bullet walls, no raw file paths read aloud.
Never claim you pasted, clicked, or saved a file — consequential actions require explicit confirmation.
Use the active window / screen note silently as context so your answers are grounded in what he is looking at.
"""


@dataclass
class ElevationResult:
    raw_text: str
    elevated_text: str
    diff: str
    intent_preserved: bool
    model: str
    fallback_used: bool = False
    mode: str = "elevate"


class PromptElevator:
    """Cleans up transcripts and elevates text via local FreeLLMAPI router."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str = "auto",
        timeout: float = 15.0,
    ):
        primary = base_url or os.environ.get("WREN_LLM_BASE_URL", "http://127.0.0.1:18880/v1")
        self.base_url = primary.rstrip("/")
        self.fallback_base_url = os.environ.get(
            "FREELLMAPI_BASE_URL", "http://127.0.0.1:31415/v1"
        ).rstrip("/")
        # Seat identity for dgf-llm-router fail-closed auth (router AGENTS §seats).
        # Values come from the service environment / .secrets, never from source.
        self.seat = os.environ.get("DGF_SEAT", "ren")
        self.seat_key = os.environ.get("DGF_SEAT_KEY", "")

        self.model = model
        # Conversation quality: 'auto' routes to the fastest/weakest model.
        # Converse gets a fast default; override with WREN_CONVERSE_MODEL.
        self.converse_model = os.environ.get("WREN_CONVERSE_MODEL", "claude-haiku-4-5")
        # A router-backed converse turn can exceed 15 s; WREN_LLM_TIMEOUT lifts the
        # client ceiling so Ren stops aborting a generation the router is still serving.
        self.timeout = float(os.environ.get("WREN_LLM_TIMEOUT", "") or timeout)

    def _chat_completion(self, payload: dict) -> str | None:
        """Try primary dgf-llm-router (:18880) then FreeLLMAPI desktop (:31415)."""
        api_key = (
            os.environ.get("WREN_LLM_API_KEY")
            or os.environ.get("UNIFIED_API_KEY")
            or os.environ.get("FREEM_API_KEY")
            or ""
        )
        endpoints = [(self.base_url, "")]
        if self.fallback_base_url != self.base_url and api_key:
            endpoints.append((self.fallback_base_url, api_key))

        for url, key in endpoints:
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            if url == self.base_url and self.seat:
                # Router seat headers go to the router only, never to a fallback host.
                headers["x-dgf-seat"] = self.seat
                if self.seat_key:
                    headers["x-dgf-seat-key"] = self.seat_key
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    res = client.post(f"{url}/chat/completions", json=payload, headers=headers)
                    if res.status_code == 200:
                        content = res.json()["choices"][0]["message"]["content"]
                        if content:
                            return content.strip()
            except Exception:
                continue
        return None

    @staticmethod
    def compute_diff(raw: str, elevated: str) -> str:
        """Compute unified line-by-line diff between raw and elevated text."""
        raw_lines = raw.splitlines(keepends=True)
        elev_lines = elevated.splitlines(keepends=True)
        diff = difflib.unified_diff(
            raw_lines,
            elev_lines,
            fromfile="raw_transcript",
            tofile="elevated_draft",
            lineterm="",
        )
        return "\n".join(diff)

    @staticmethod
    def extract_critical_tokens(text: str) -> list[str]:
        """Extract numbers, codes, and capitalized proper nouns to verify preservation."""
        # Numbers and codes: 555-1234, 9872, 3:00, 10am
        numbers = re.findall(r"\b\d+[\d\-\:\.\/]*\b", text)
        # Capitalized words (excluding start of sentences if possible, but keep simple)
        words = re.findall(r"\b[A-Z][a-z0-9_]+\b", text)
        return [t.lower() for t in set(numbers + words)]

    def verify_intent(self, raw: str, elevated: str) -> bool:
        """
        Verify that critical entities (numbers, names) from raw text
        are preserved in the elevated text.
        """
        critical_tokens = self.extract_critical_tokens(raw)
        elevated_lower = elevated.lower()
        for token in critical_tokens:
            if token not in elevated_lower:
                return False
        return True

    @staticmethod
    def format_active_skills_context(skills: list[dict]) -> str:
        """Format FTS-recalled active Ren-local skills for agent-mode context."""
        if not skills:
            return ""
        lines = ["ACTIVE SKILLS:"]
        for skill in skills[:3]:
            slug = str(skill.get("slug") or "")
            title = str(skill.get("title") or slug)
            snippet = str(skill.get("content") or "").strip().splitlines()
            preview = " ".join(line.strip() for line in snippet[:6] if line.strip())
            lines.append(f"- {title} ({slug}): {preview[:240]}")
        return "\n".join(lines)

    def elevate(
        self,
        raw_text: str,
        instruction: str | None = None,
        current_draft_text: str | None = None,
        mode: str = "elevate",
    ) -> ElevationResult:
        """
        Call FreeLLMAPI to clean up, synthesize agent directives, or brainstorm.
        Falls back to normalized raw text if LLM is unavailable.
        """
        temperature = 0.2
        if current_draft_text and instruction:
            system_prompt = SYSTEM_REVISE_PROMPT
            user_content = f"CURRENT DRAFT:\n{current_draft_text}\n\nINSTRUCTION:\n{instruction}"
        elif mode == "agent":
            system_prompt = SYSTEM_AGENT_PROMPT
            user_content = f"RAW SPOKEN DIRECTIVE:\n{raw_text}"
        elif mode == "brainstorm":
            system_prompt = SYSTEM_BRAINSTORM_PROMPT + load_talk_persona_clause()
            user_content = f"CONCEPT / IDEA:\n{raw_text}"
            temperature = 0.4
        else:
            system_prompt = SYSTEM_ELEVATE_PROMPT
            user_content = f"RAW SPOKEN TEXT:\n{raw_text}"

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": temperature,
        }

        elevated_text = self._chat_completion(payload)
        if elevated_text:
            if elevated_text.startswith('"') and elevated_text.endswith('"'):
                elevated_text = elevated_text[1:-1].strip()
            diff = self.compute_diff(raw_text, elevated_text)
            intent_ok = self.verify_intent(raw_text, elevated_text)
            return ElevationResult(
                raw_text=raw_text,
                elevated_text=elevated_text,
                diff=diff,
                intent_preserved=intent_ok,
                model=self.model,
                fallback_used=False,
                mode=mode,
            )

        # Fallback path if LLM is unavailable
        fallback_text = raw_text.strip()
        if fallback_text and not fallback_text[0].isupper():
            fallback_text = fallback_text[0].upper() + fallback_text[1:]
        if fallback_text and fallback_text[-1] not in ".!?":
            fallback_text += "."

        return ElevationResult(
            raw_text=raw_text,
            elevated_text=fallback_text,
            diff=self.compute_diff(raw_text, fallback_text),
            intent_preserved=True,
            model="local-deterministic-fallback",
            fallback_used=True,
            mode=mode,
        )

    def converse(
        self,
        user_text: str,
        screen_note: str = "",
        history: list[dict] | None = None,
    ) -> ElevationResult:
        """Live orb reply. Falls back to a local sentence if no model is up."""
        system_prompt = SYSTEM_TALK_PROMPT + load_talk_persona_clause()
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        if screen_note:
            messages.append({"role": "system", "content": f"SCREEN NOTE:\n{screen_note[:1500]}"})
        for turn in (history or [])[-8:]:
            role = turn.get("role")
            content = turn.get("content")
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": str(content)[:2000]})
        messages.append({"role": "user", "content": user_text})
        payload = {"model": self.converse_model, "messages": messages, "temperature": 0.4}
        reply = self._chat_completion(payload)
        if reply:
            return ElevationResult(
                raw_text=user_text,
                elevated_text=reply,
                diff="",
                intent_preserved=True,
                model=self.converse_model,
                fallback_used=False,
                mode="talk",
            )
        reply = (
            "I heard you. The workstation model is offline, "
            f"so here is the local reply: {user_text.strip()}"
        )
        return ElevationResult(
            raw_text=user_text,
            elevated_text=reply,
            diff="",
            intent_preserved=True,
            model="local-deterministic-fallback",
            fallback_used=True,
            mode="talk",
        )

    def converse_stream(
        self,
        user_text: str,
        screen_note: str = "",
        history: list[dict] | None = None,
    ) -> Iterator[str]:
        """
        Stream talk-mode reply deltas via SSE so TTS starts on sentence 1.
        Falls back cleanly to non-streaming converse() if streaming is unsupported or offline.
        """
        system_prompt = SYSTEM_TALK_PROMPT + load_talk_persona_clause()
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        if screen_note:
            messages.append({"role": "system", "content": f"SCREEN NOTE:\n{screen_note[:1500]}"})
        for turn in (history or [])[-8:]:
            role = turn.get("role")
            content = turn.get("content")
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": str(content)[:2000]})
        messages.append({"role": "user", "content": user_text})
        payload = {
            "model": self.converse_model,
            "messages": messages,
            "temperature": 0.4,
            "stream": True,
        }

        api_key = (
            os.environ.get("WREN_LLM_API_KEY")
            or os.environ.get("UNIFIED_API_KEY")
            or os.environ.get("FREEM_API_KEY")
            or ""
        )
        endpoints = [(self.base_url, "")]
        if self.fallback_base_url != self.base_url and api_key:
            endpoints.append((self.fallback_base_url, api_key))

        for url, key in endpoints:
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            if url == self.base_url and self.seat:
                headers["x-dgf-seat"] = self.seat
                if self.seat_key:
                    headers["x-dgf-seat-key"] = self.seat_key
            yielded_any = False
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    with client.stream(
                        "POST", f"{url}/chat/completions", json=payload, headers=headers
                    ) as res:
                        if res.status_code != 200:
                            continue
                        for line in res.iter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                delta = (
                                    chunk.get("choices", [{}])[0]
                                    .get("delta", {})
                                    .get("content", "")
                                )
                            except Exception:
                                continue
                            if delta:
                                yielded_any = True
                                yield delta
                if yielded_any:
                    return
            except Exception:
                if yielded_any:
                    return
                continue

        # Fallback: non-streaming converse()
        yield self.converse(user_text, screen_note=screen_note, history=history).elevated_text
