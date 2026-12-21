from enum import StrEnum
from hashlib import sha256


class ChatActionEnum(StrEnum):
    TYPING = "typing"
    UPLOAD_VIDEO = "upload_video"
    UPLOAD_PHOTO = "upload_photo"
    UPLOAD_DOCUMENT = "upload_document"
    RECORD_AUDIO = "record_audio"
    UPLOAD_AUDIO = "upload_audio"
    UPLOAD_VIDEO_NOTE = "upload_video_note"
    CHOOSE_STICKER = "choose_sticker"


TG_CHAT_ACTIONS = {
    ChatActionEnum.TYPING: "typing",
    ChatActionEnum.UPLOAD_VIDEO: "upload_video",
    ChatActionEnum.UPLOAD_PHOTO: "upload_photo",
    ChatActionEnum.UPLOAD_DOCUMENT: "upload_document",
    ChatActionEnum.RECORD_AUDIO: "record_audio",
    ChatActionEnum.UPLOAD_AUDIO: "upload_audio",
    ChatActionEnum.UPLOAD_VIDEO_NOTE: "upload_video_note",
    ChatActionEnum.CHOOSE_STICKER: "choose_sticker",
}


def chat_target(chat_id: int | str, message_thread_id: int | None = None) -> dict[str, str]:
    """Correlate the actual Telegram destination without adding raw IDs to diagnostics."""
    peer = str(chat_id)
    kind = "private" if peer.isdecimal() else "group_or_channel" if peer.startswith("-") else "unknown"
    return {
        "chat_ref": sha256(peer.encode()).hexdigest()[:12],
        "peer_kind": kind,
        "topic_ref": sha256(f"{peer}:{message_thread_id}".encode()).hexdigest()[:12] if message_thread_id else "-",
    }
