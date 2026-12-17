"""Call-back fix (additive: nothing in app.py / call_features.py is edited or removed).

Problem: when someone declined the AI's call and rang the AI number back, the AI did not speak the
dashboard's "Missed-call greeting" and "Incoming call instructions". Three causes:

1. "Incoming calls work exactly like outgoing calls" (inbound_same_as_outbound, ON by default) made the
   app use the OUTGOING greeting/instructions and ignore the two incoming boxes.
2. _inbound_prompt_text() threw the "Incoming call instructions" away and used the built-in English script
   whenever they looked like a copy of the outgoing script.
3. A declined call never ends cleanly, so the contact stays "Calling" with its outbound script saved. The
   on-start hook then thought the call-back was OUR outgoing call and returned the outbound script again.

install(app_module) swaps in corrected versions of three functions. Everything else is unchanged.
"""
import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime

from fastapi import Request  # same class app.py uses; imported here so editors can type-check the route functions
from copy import deepcopy

# last time WE dialled a number (last 10 digits -> epoch seconds). Our own call's on-start hook fires within
# the ring time, so a "Calling" contact whose dial is older than this is a call-back, not our outgoing call.
DIAL_TIMES = {}
OUTBOUND_HOOK_WINDOW_SECONDS = 90


# Language-first: every call opens by asking which language the person prefers.
# LANGUAGE_FIRST_MODE (.env): "both" (default: outgoing + call-back calls), "inbound" (call-backs only), "off".
# It can also be turned off from state.json with agent.ask_language_first = false.
LANGUAGE_QUESTION = ("வணக்கம்! Hello! Which language would you prefer: Tamil, English, "
                     "or any other language?")


def _language_first_enabled(state, direction):
    agent = state.get("agent", {})
    if agent.get("ask_language_first", True) is False:
        return False
    # A person calling BACK hears the dashboard's "Missed-call greeting" (and follows the "Incoming call instructions")
    # exactly as typed. The language question would replace that greeting, so it is skipped whenever the
    # Missed-call greeting box has text. (Empty box: the language question is used as before.)
    if direction == "inbound" and str(agent.get("inbound_greeting", "") or "").strip():
        return False
    mode = os.getenv("LANGUAGE_FIRST_MODE", "both").strip().lower()
    return mode == "both" or (mode == "inbound" and direction == "inbound")


def apply_language_first(ctx, default_language):
    """Replace the opening line by the language question and tell the AI what to say once they answer."""
    greeting = str(ctx.get("opening_message") or "").strip()
    instructions = str(ctx.get("call_instructions") or "").strip()
    block = (
        "LANGUAGE FIRST (this overrides any other line about the opening or about language):\n"
        "The opening line you have just spoken only asked which language the person prefers (Tamil, English or any "
        "other language). The greeting has NOT been spoken yet.\n"
        "1. Wait for their answer. Do nothing else first.\n"
        "2. As soon as they name a language (for example Marathi, Hindi, Telugu, English), speak ONLY in that language "
        "for the rest of the call, including every question and the closing. Also switch if they simply start speaking "
        "another language.\n"
        "3. Your first sentence in that language is the GREETING below, rendered naturally in their language. Then "
        "continue with the INSTRUCTIONS below, also in their language, one short question at a time.\n"
        f"4. If the answer is unclear, ask once more very simply; if still unclear, continue in {default_language}.\n"
        "5. Never ask about language again. Keep names, dates and the venue exactly as given.\n\n"
        f"GREETING TO SAY AFTER THEY CHOOSE (translate it into their language):\n{greeting}\n\n"
        "INSTRUCTIONS (follow them, in the person's chosen language):"
    )
    ctx["opening_message"] = LANGUAGE_QUESTION
    ctx["call_instructions"] = "\n".join(x for x in (block, instructions) if x)
    ctx["language_first"] = True
    return ctx


# Parallel calling: "☎ Real Campaign" keeps N calls running at the same time (dropdown 10/20/30/40/50).
ALLOWED_CONCURRENCY = (10, 20, 30, 40, 50)
DEFAULT_CONCURRENCY = 10
FILL_LOCK = threading.Lock()  # keeps the "how many calls are running" count consistent between threads


def concurrency_of(state):
    try:
        n = int((state or {}).get("concurrent_calls") or DEFAULT_CONCURRENCY)
    except (TypeError, ValueError):
        n = DEFAULT_CONCURRENCY
    return n if n in ALLOWED_CONCURRENCY else DEFAULT_CONCURRENCY


def _key(phone):
    return re.sub(r"\D", "", str(phone or ""))[-10:]


def install(m):
    """m = the app module (pass sys.modules[__name__] from app.py)."""
    cf = m.cf
    original_build = m.build_inbound_context
    original_dial = m.start_sarvam_outbound

    # --- remember when we dial (the real dial function is called unchanged) -----------------------------
    def start_sarvam_outbound_tracked(*args, **kwargs):
        phone = args[0] if args else kwargs.get("phone", "")
        DIAL_TIMES[_key(phone)] = time.time()
        return original_dial(*args, **kwargs)

    m.start_sarvam_outbound = start_sarvam_outbound_tracked

    # --- 2. use the dashboard's Incoming call instructions exactly as typed ----------------------------
    def _inbound_prompt_text(agent):
        saved = str(agent.get("inbound_prompt", "") or "").strip()
        return saved or cf.DEFAULT_INBOUND_PROMPT

    m._inbound_prompt_text = _inbound_prompt_text

    # --- 1. call-backs follow the two incoming boxes whenever they have text ---------------------------
    def build_inbound_context(state, contact):
        agent = state.get("agent", {})
        greeting = str(agent.get("inbound_greeting", "") or "").strip()
        prompt = str(agent.get("inbound_prompt", "") or "").strip()
        if not greeting and not prompt:
            # nothing typed in the incoming boxes: keep the app's original behaviour untouched
            return original_build(state, contact)

        patched = dict(state)
        patched["agent"] = dict(agent, inbound_same_as_outbound=False)
        ctx = original_build(patched, contact)  # builds style, event facts, language, voice, time limit...

        none_saved = "EVENT FACTS: none saved; say you do not have event details."
        if prompt and none_saved in ctx.get("call_instructions", ""):
            # the typed Incoming call instructions already hold the event details: do not tell the AI it has none
            ctx["call_instructions"] = ctx["call_instructions"].replace(none_saved, "").lstrip("\n")
        if greeting:
            name = str((contact or {}).get("name", "") or "").strip()
            subject, event_sentence, event_name = m._spoken_event_sentence(state)
            _, facts = m.intro_event_details(state)
            template = greeting.replace("{event_intro}", subject)
            if not name:  # unknown number: no name to say, so drop the {name} placeholder
                template = re.sub(r"\s*\{name\}", "", template)
            ctx["opening_message"] = m.render_greeting(
                template, name, subject, event_sentence, event_name, facts,
                ai_name=str(agent.get("ai_name", "") or ""))
        return ctx

    core_inbound = build_inbound_context

    def build_inbound_context(state, contact):  # noqa: F811  (adds language-first on top of the call-back context)
        ctx = core_inbound(state, contact)
        if _language_first_enabled(state, "inbound"):
            agent = state.get("agent", {})
            default = m.LANGUAGE_NAMES.get(str(agent.get("voice_language", "") or ""), "English")
            ctx = apply_language_first(ctx, default)
        return ctx

    m.build_inbound_context = build_inbound_context

    # outgoing calls: same language question first
    original_real = m.build_real_call_context

    def build_real_call_context(state, contact, attempt=1):
        ctx = original_real(state, contact, attempt)
        if _language_first_enabled(state, "outbound"):
            agent = state.get("agent", {})
            default = m.LANGUAGE_NAMES.get(str(agent.get("voice_language", "") or ""), "English")
            ctx = apply_language_first(ctx, default)
        return ctx

    m.build_real_call_context = build_real_call_context

    # --- 3. a declined/stale "Calling" contact must not turn a call-back into the outbound script -------
    def _inbound_context_for(request, phone):
        if not m._hook_token_ok(request):
            m._note_diag("hook_rejected")
            print("INBOUND HOOK REJECTED: missing/invalid token (use header X-Instructions-Token or ?token=)", flush=True)
            raise m.HTTPException(status_code=401, detail="Missing or invalid token")
        try:
            state = m.load_state()
            contact = cf.find_contact_by_phone(state, phone)
            if not contact:
                d = cf.digits(phone)
                own = cf.digits(m.os.getenv("SARVAM_PHONE_NUMBER", ""))
                if len(d) < 7 or (own and d[-10:] == own[-10:]):
                    called = [c for c in state.get("contacts", []) if int(c.get("attempts") or 0) > 0]
                    if len(called) == 1:
                        contact = called[0]
                        print("INBOUND HOOK: number unusable, matched the only called contact", flush=True)
                m._note_diag("hook_phone_seen", digits=len(d), last4=d[-4:], unusable=len(d) < 7)

            dialled_at = DIAL_TIMES.get(_key((contact or {}).get("phone")), 0)
            dialled_just_now = (time.time() - dialled_at) <= OUTBOUND_HOOK_WINDOW_SECONDS
            if (contact and contact.get("status") in {"Starting", "Calling"}
                    and contact.get("outbound_call_instructions")
                    and state.get("agent", {}).get("one_agent_id")
                    and dialled_just_now):
                ctx = {"opening_message": contact.get("outbound_opening_message", ""),
                       "call_instructions": contact["outbound_call_instructions"], "scenario": "outbound"}
                m._note_diag("hook_ok", phone_last4=cf.digits(phone)[-4:], scenario="outbound")
                print("INBOUND HOOK OK: outbound (shared agent)", cf.digits(phone)[-4:], flush=True)
                return ctx
            ctx = m.build_inbound_context(state, contact)
        except Exception as exc:  # never fail: a failed hook means a silent call
            print("INBOUND HOOK ERROR, using fallback:", type(exc).__name__, flush=True)
            ctx = m._fallback_inbound_context()
        m._note_diag("hook_ok", phone_last4=cf.digits(phone)[-4:], scenario=ctx.get("scenario"))
        print("INBOUND HOOK OK:", ctx.get("scenario"), cf.digits(phone)[-4:], flush=True)
        return ctx

    m._inbound_context_for = _inbound_context_for
    print("Call-back fix active: incoming calls use the dashboard Missed-call greeting + Incoming call instructions", flush=True)


    # =====================================================================================================
    # Parallel calls, 20,000-contact friendliness
    # =====================================================================================================
    ACTIVE = {"Starting", "Calling"}

    def _active_count(state):
        return sum(1 for c in state.get("contacts", []) if c.get("status") in ACTIVE)

    def fill_slots():
        """Start calls until N are running. Safe to call from several threads at once."""
        with FILL_LOCK:
            failures = 0
            for _ in range(500):
                state = m.load_state()
                if not state.get("campaign_started"):
                    return
                if _active_count(state) >= concurrency_of(state):
                    return
                contact = m.get_next_real_contact(state)
                if not contact:
                    return
                try:
                    m.start_real_contact_call(contact)
                    failures = 0
                except Exception as exc:  # that contact is marked Failed by the app; keep going
                    failures += 1
                    print("PARALLEL CALL LAUNCH FAILED:", type(exc).__name__, str(exc)[:160], flush=True)
                    if failures >= 3:  # 3 in a row = a setup/credit problem, stop hammering Sarvam
                        return

    original_next = m.start_next_real_call

    def start_next_real_call():
        """Called whenever a call finishes: refill the free slots (original logic ends the campaign)."""
        fill_slots()
        state = m.load_state()
        if state.get("campaign_started") and m.get_next_real_contact(state) is None:
            return original_next()  # nothing left to dial: its "campaign finished?" check runs
        return None

    m.start_next_real_call = start_next_real_call

    def run_due_retry():
        """Place due retries into the free slots (original placed one retry, and only when nothing was running)."""
        with FILL_LOCK:
            state = m.load_state()
            if not state.get("campaign_started"):
                return None
            settings = cf.retry_settings(state.get("agent"))
            if not settings["retry_enabled"] or not m.sarvam_configured():
                return None
            free = concurrency_of(state) - _active_count(state)
            if free <= 0:
                return None
            now = datetime.now()
            due = [c for c in state.get("contacts", []) if cf.due_for_retry(c, settings, now)][:free]
            last = None
            for d in due:
                with m.STATE_LOCK:
                    state = m.load_state()
                    target = next((c for c in state["contacts"]
                                   if c.get("phone") == d.get("phone") and c.get("name") == d.get("name")), None)
                    if not target or target.get("status") not in cf.RETRYABLE_STATUSES:
                        continue
                    target["status"] = "Queued"
                    m.save_state(state)
                print("AUTO-RETRY calling:", d.get("name"), "attempt", int(d.get("attempts") or 1) + 1, flush=True)
                try:
                    last = m.start_real_contact_call(d)
                except Exception as exc:
                    print("AUTO-RETRY ERROR:", type(exc).__name__, str(exc)[:200], flush=True)
            return last

    m.run_due_retry = run_due_retry

    # --- "☎ Real Campaign" click: original starts the first call, then the rest of the N slots are filled ------
    def _wrap_campaign_route():
        for route in m.app.router.routes:
            if getattr(route, "path", None) == "/api/campaign/real/run" and "POST" in getattr(route, "methods", ()):
                original_endpoint = route.dependant.call

                async def real_campaign_parallel(request: Request):
                    result = await original_endpoint(request)  # checks, campaign_started=True, first call
                    state = m.load_state()
                    n = concurrency_of(state)
                    if state.get("campaign_started"):
                        threading.Thread(target=fill_slots, daemon=True).start()
                    if isinstance(result, dict):
                        result["concurrent_calls"] = n
                        if not result.get("finished"):
                            result["message"] = f"Calling {n} contacts at a time."
                    return result

                route.dependant.call = real_campaign_parallel
                route.endpoint = real_campaign_parallel
                return True
        return False

    if not _wrap_campaign_route():
        print("WARNING: could not find /api/campaign/real/run; parallel calling not active", flush=True)

    # --- dropdown backend: GET/POST /api/campaign/concurrency --------------------------------------------
    async def get_concurrency(request: Request):
        return {"concurrent_calls": concurrency_of(m.load_state()), "allowed": list(ALLOWED_CONCURRENCY)}

    async def set_concurrency(request: Request):
        data = await request.json()
        try:
            n = int(data.get("concurrent_calls"))
        except (TypeError, ValueError, AttributeError):
            n = 0
        if n not in ALLOWED_CONCURRENCY:
            raise m.HTTPException(status_code=400, detail="Choose 10, 20, 30, 40 or 50 calls at a time.")
        with m.STATE_LOCK:
            state = m.load_state()
            state["concurrent_calls"] = n
            m.save_state(state)
        if state.get("campaign_started"):  # running campaign: use the new number straight away
            threading.Thread(target=fill_slots, daemon=True).start()
        return {"ok": True, "concurrent_calls": n}

    m.app.add_api_route("/api/campaign/concurrency", get_concurrency, methods=["GET"])
    m.app.add_api_route("/api/campaign/concurrency", set_concurrency, methods=["POST"])

    # --- keep a 20,000-contact list fast ----------------------------------------------------------------------
    original_public = m.public_state

    def public_state():
        data = original_public()
        for c in data.get("contacts", []):  # large per-call scripts the dashboard never shows
            c.pop("outbound_call_instructions", None)
            c.pop("outbound_opening_message", None)
        return data

    m.public_state = public_state

    def save_state(state):  # same atomic write, compact JSON (about half the size / time of indent=2)
        with m.STATE_LOCK:
            m.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            temporary = m.STATE_FILE.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, m.STATE_FILE)

    m.save_state = save_state

    try:  # compress big /api/state responses (20,000 contacts is several MB of JSON)
        from starlette.middleware.gzip import GZipMiddleware
        m.app.add_middleware(GZipMiddleware, minimum_size=1000)
    except Exception as exc:
        print("gzip not enabled:", type(exc).__name__, flush=True)

    print("Parallel calling active: Real Campaign runs 10/20/30/40/50 calls at a time (dropdown)", flush=True)