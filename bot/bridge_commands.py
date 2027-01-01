"""The bridge commands shared by the Telegram and Bale adapters: texts and side effects, no Bot API calls of their own.

Every function returns the (Persian) text to show; backticks mark a copyable command and are turned into code spans (Telegram) or
removed (Bale) by the adapter.
"""
import config
from bot import menu, messages
from core.bridge import BridgeError, LABELS, REDEEM_BAD, REDEEM_OK, REDEEM_SAME_SIDE, REDEEM_STORE_DOWN, REDEEM_THROTTLED
from core.bridge import STORE_DOWN_TEXT, UNAVAILABLE_TEXT, normalize_code, other, service
from core.session import PLATFORM_TELEGRAM, sessions

LINK_URLS = {   # platform of the bot to open -> deep link template
    PLATFORM_TELEGRAM: "https://t.me/{name}?start={payload}",
    "bale": "https://ble.ir/{name}?start={payload}",
}


def peer_label(platform):
    return LABELS[other(platform)]


def state(platform, chat_id, session):
    """The menu's view of the bridge for this chat: None when it is unavailable (the menu then hides it)."""
    if not service.available():
        return None
    return menu.BridgeState(linked=service.partner(platform, chat_id) is not None, on=session.bridge_on)


def mode_on(platform, chat_id):
    """True when this chat is linked and in bridge mode (what it sends goes over, not to the AI)."""
    session = sessions.get(platform, chat_id)   # get, not peek: after a restart the saved switch is read when the session is created
    return bool(session.bridge_on and service.partner(platform, chat_id))


def issue(platform, chat_id):
    """A link code for this chat: ``(text, url)``. The url opens the other bot with the code in its Start; None when unknown."""
    if not service.available():
        return UNAVAILABLE_TEXT, None
    code = service.create_code(platform, chat_id)
    if code is None:
        return "الان چند کد اتصال باز است؛ کمی بعد دوباره امتحان کنید.", None
    target = other(platform)
    name = service.username_of(target)
    prefix = "T_" if platform == PLATFORM_TELEGRAM else "B_"   # T_ = made on Telegram (redeemed in Bale), B_ = made on Bale
    url = LINK_URLS[target].format(name=name, payload=prefix + code) if name else None
    return messages.bridge_link_text(code, LABELS[target], url is not None, config.BRIDGE_CODE_TTL_SECONDS // 60), url


def redeem(platform, chat_id, arg):
    """``/link <code>`` or a deep-link payload. On success both chats are told."""
    if not service.available():
        return UNAVAILABLE_TEXT
    if not (arg or "").strip():
        return messages.BRIDGE_LINK_USAGE
    status, partner_chat = service.redeem(platform, chat_id, arg)
    if status == REDEEM_OK:
        for side, chat in ((platform, chat_id), (other(platform), partner_chat)):
            session = sessions.peek(side, chat)
            if session is not None:
                session.set_bridge_on(False)
        service.notify(other(platform), partner_chat, messages.BRIDGE_LINKED_NOTICE.format(peer=LABELS[platform]))
        return messages.BRIDGE_LINKED_NOTICE.format(peer=peer_label(platform))
    return {
        REDEEM_SAME_SIDE: messages.BRIDGE_SAME_SIDE.format(peer=peer_label(platform)),
        REDEEM_THROTTLED: messages.BRIDGE_THROTTLED,
        REDEEM_STORE_DOWN: STORE_DOWN_TEXT,
        REDEEM_BAD: messages.BRIDGE_BAD_CODE,
    }[status]


def looks_like_payload(text):
    """True for the ``T_CODE`` / ``B_CODE`` payload of a deep link (so ``/start`` can tell it from a plain start)."""
    return bool(normalize_code(text)) and (text or "").strip()[:2].upper() in ("T_", "B_")


def unlink(platform, chat_id, session):
    if not service.available():
        return UNAVAILABLE_TEXT
    try:
        old = service.unlink(platform, chat_id)
    except BridgeError as e:
        return str(e)
    if old is None:
        return messages.BRIDGE_NOT_LINKED
    session.set_bridge_on(False)
    partner_session = sessions.peek(*old)
    if partner_session is not None:
        partner_session.set_bridge_on(False)
    service.notify(old[0], old[1], messages.BRIDGE_UNLINKED)
    return messages.BRIDGE_UNLINKED


def set_mode(platform, chat_id, session, on):
    if not service.available():
        return UNAVAILABLE_TEXT
    if service.partner(platform, chat_id) is None:
        session.set_bridge_on(False)
        return messages.BRIDGE_NEEDS_LINK
    session.set_bridge_on(on)
    return messages.BRIDGE_ON_TEXT.format(peer=peer_label(platform)) if on else messages.BRIDGE_OFF_TEXT
