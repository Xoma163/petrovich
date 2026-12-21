import random
from urllib.parse import urlparse

from apps.bot.consts import RoleEnum, PlatformEnum
from apps.bot.core.bot.telegram.tg_bot import TgBot
from apps.bot.core.event.event import Event
from apps.bot.core.messages.attachments.audio import AudioAttachment
from apps.bot.core.messages.attachments.link import LinkAttachment
from apps.bot.core.messages.attachments.video import VideoAttachment
from apps.bot.core.messages.response_message import ResponseMessage, ResponseMessageItem
from apps.bot.core.messages.telegram.parse_mode import TelegramParseMode
from apps.commands.command import AcceptExtraCommand
from apps.commands.help_text import HelpText, HelpTextArgument, HelpTextKey, HelpTextItem
from apps.commands.media_command.service import MediaService, MediaServiceResponse, MediaKeys
from apps.commands.media_command.services.boosty import BoostyService
from apps.commands.media_command.services.coub import CoubService
from apps.commands.media_command.services.instagram import InstagramService
from apps.commands.media_command.services.pinterest import PinterestService
from apps.commands.media_command.services.reddit import RedditService
from apps.commands.media_command.services.tiktok import TikTokPhotoResponse, TikTokService
from apps.commands.media_command.services.twitch_clips import TwitchClipsService
from apps.commands.media_command.services.twitter import TwitterService
from apps.commands.media_command.services.vk_video import VKVideoService
from apps.commands.media_command.services.yandex_music import YandexMusicService
from apps.commands.media_command.services.youtube_music import YoutubeMusicService
from apps.commands.media_command.services.youtube_video import YoutubeVideoService
from apps.shared.exceptions import PWarning
from apps.shared.utils.markdown import markdown_wrap_symbols
from apps.shared.utils.media_errors import media_request_errors
from apps.shared.utils.media_logging import media_log_filter
from apps.shared.utils.utils import get_urls_from_text, get_flat_list
from apps.shared.utils.video.video_handler import VideoHandler


class Media(AcceptExtraCommand):
    name = "медиа"
    names = ["media"]

    help_text = HelpText(
        commands_text="скачивает видео/фото из соцсетей и присылает его",
        help_texts=[
            HelpTextItem(
                RoleEnum.USER,
                [HelpTextArgument("(ссылка на видео/пост)", "скачивает видео из соцсетей и присылает его")],
            ),
        ],
        help_text_keys=[
            HelpTextItem(
                RoleEnum.USER,
                [
                    HelpTextKey(
                        MediaKeys.NO_MEDIA_KEYS[0],
                        MediaKeys.NO_MEDIA_KEYS[1:],
                        "позволяет не запускать команду",
                    ),
                    HelpTextKey(
                        MediaKeys.AUDIO_ONLY_KEYS[0],  # noqa
                        MediaKeys.AUDIO_ONLY_KEYS[1:],  # noqa
                        "позволяет скачивать аудиодорожку для видео",
                    ),
                    HelpTextKey(
                        MediaKeys.HIGH_RESOLUTION_KEYS[0],  # noqa
                        MediaKeys.HIGH_RESOLUTION_KEYS[1:],  # noqa
                        "присылает видео в максимальном качестве (VK Video/Youtube Video/Boosty)",
                    ),
                    HelpTextKey(
                        MediaKeys.FORCE_CACHE_KEYS[0],  # noqa
                        MediaKeys.FORCE_CACHE_KEYS[1:],  # noqa
                        "позволяет загрузить видео в онлайн-кэш (VK Video/Youtube Video/Телеканал Ю)",
                    ),
                    HelpTextKey(
                        MediaKeys.FORCE_KEYS[0],  # noqa
                        MediaKeys.FORCE_KEYS[1:],  # noqa
                        "позволяет загрузить видео принудительно (Youtube Video)",
                    ),
                    HelpTextKey(
                        MediaKeys.SPOILER_KEYS[0],  # noqa
                        MediaKeys.SPOILER_KEYS[1:],  # noqa
                        "позволяет скрыть пост спойлером",
                    ),
                    HelpTextKey(
                        MediaKeys.LANGUAGE_RU_KEYS[0],
                        MediaKeys.LANGUAGE_RU_KEYS[1:],
                        "выбирает русскую аудиодорожку YouTube",
                    ),
                    HelpTextKey(
                        MediaKeys.LANGUAGE_EN_KEYS[0],
                        MediaKeys.LANGUAGE_EN_KEYS[1:],
                        "выбирает английскую аудиодорожку YouTube",
                    ),
                ],
            ),
            HelpTextItem(
                RoleEnum.ADMIN,
                [
                    HelpTextKey(
                        MediaKeys.SAVE_TO_DISK_KEYS[0],
                        MediaKeys.SAVE_TO_DISK_KEYS[1:],  # noqa
                        "сохраняет видео в локальную директорию",
                    ),
                ],
            ),
        ],
        extra_text=(
            "Поддерживаемые соцсети: Youtube Video/Youtube Music/Reddit/TikTok/Instagram/Twitter/"
            "Yandex Music/Pinterest/Coub/VK Video/TwitchClips/Boosty\n"
            "\n"
            "Некоторые сервисы доступны только доверенным пользователям: Yandex Music, Instagram\n"
            "Для «Актуального» в Instagram бот показывает только количество фото и видео\n"
            "Для фотопубликаций TikTok бот сначала присылает музыку, если она доступна, затем фото с источником\n"
            "По умолчанию видео для Youtube/VK Video/Boosty качается в качестве до 1080p\n"
            "Без явного вызова /медиа видео из Youtube в чате качаются только если длина видоса менее 2 минут или это Shorts\n"
            "\n"
            "Для работы достаточно прислать только ссылку\n"
            "Для того чтобы бот подчищал ссылки присланные пользователями в группах, необходимо выдать права на удаление сообщений"
        ),
    )

    platforms = [PlatformEnum.TG]
    attachments = [LinkAttachment]

    bot: TgBot

    SERVICES = [
        YoutubeVideoService,
        YoutubeMusicService,
        VKVideoService,
        TikTokService,
        RedditService,
        InstagramService,
        TwitterService,
        YandexMusicService,
        PinterestService,
        CoubService,
        TwitchClipsService,
        BoostyService,
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.has_command_name = None

    @classmethod
    def all_urls(cls) -> list[str]:
        return get_flat_list([x.urls() for x in cls.SERVICES])

    @classmethod
    def accept_extra(cls, event: Event) -> bool:
        result = False
        if event.message and not event.message.mentioned:
            media_keys = MediaKeys(event.message.keys, event.message.short_keys)
            if media_keys.no_media:
                return False
            all_urls = get_urls_from_text(event.message.clear_case)
            for url in all_urls:
                message_is_media_link = urlparse(url).hostname in cls.all_urls()
                if message_is_media_link:
                    result = True
                    break

        from apps.commands.meme.commands.meme import Meme as MemeCommand

        event_command = event.message.command
        if result and event_command == MemeCommand.name or event_command in MemeCommand.names:
            return False
        return result

    def start(self) -> ResponseMessage:
        source = self._get_source_link()
        media_keys = MediaKeys(self.event.message.keys, self.event.message.short_keys)

        service_class, chosen_url = self._get_service_and_chosen_url(source)
        service = service_class(self.bot, self.event, media_keys=media_keys, has_command_name=self.has_command_name)
        service.check_sender_role()
        service.check_valid_url(chosen_url)

        with media_log_filter.set(self.event.log_filter), media_request_errors():
            media_response = service.get_content_by_url(chosen_url)

        if media_response.summary_only:
            # A summary does not replace the original message with the link.
            source_event = self.event if self.event.has_attachment(LinkAttachment) else self.event.fwd[0]
            return ResponseMessage(
                ResponseMessageItem(
                    text=media_response.text,
                    reply_to=source_event.message.id,
                    disable_web_page_preview=True,
                )
            )

        att_is_video = bool(media_response.cache_url)
        if media_response.attachments:
            att_is_video = isinstance(media_response.attachments[0], VideoAttachment) or att_is_video  # noqa

        if media_keys.save_to_disk and att_is_video:
            self.check_sender(RoleEnum.ADMIN)
            title = media_response.video_title or str(random.randint(1000000000, 9999999999))
            service.save_to_disk(media_response, "Скачано", title)

        if media_keys.audio_only and att_is_video:
            video: VideoAttachment = media_response.attachments[0]  # noqa
            vh = VideoHandler(video=video, log_filter=self.event.log_filter)
            aa = AudioAttachment()
            aa.title = media_response.video_title
            aa.content = vh.get_audio_track()
            aa.thumbnail = video.thumbnail
            aa.thumbnail_url = video.thumbnail_url
            media_response.attachments[0] = aa  # noqa

        return self.prepare_media_response(media_response, media_keys, chosen_url, service_class)

    def _get_service_and_chosen_url(self, source) -> tuple[type[MediaService], str]:
        """
        Проверяет входные ссылки на принадлежность к какому-либо сервису
        Возвращает сервис и выбранную ссылку
        """

        hostname = urlparse(source).hostname
        for service in self.SERVICES:
            if hostname in service.urls():
                return service, source
        raise PWarning("Эта ссылка не поддерживается. Пришлите ссылку на медиа из поддерживаемого сервиса")

    def _get_extra_text(self, chosen_url) -> str:
        """
        Пользователь присылает ссылку и дополнительный текст.
        Этот метод вытягивает этот дополнительный текст
        """

        if self.has_command_name:
            args_str = " ".join(self.event.message.args_case[1:])
        else:
            args_str = self.event.message.raw

        index = args_str.find(chosen_url)
        extra_text = f"{args_str[:index].strip()}\n{args_str[index + len(chosen_url) :].strip()}"
        extra_text = extra_text if extra_text.strip() else ""

        extra_text = self._strip_extra_text_by_keys(
            self.event.message.keys,
            self.event.message.KEYS_SYMBOLS,
            extra_text,
        )
        extra_text = self._strip_extra_text_by_keys(
            self.event.message.short_keys_raw,
            self.event.message.SHORT_KEYS_SYMBOLS,
            extra_text,
        )

        extra_text = extra_text if extra_text.strip() else ""
        return extra_text

    @staticmethod
    def _strip_extra_text_by_keys(keys: list, keys_symbols: list, extra_text: str) -> str:
        for key in keys:
            for key_symbol in keys_symbols:
                full_key = key_symbol + key
                if (index := extra_text.find(full_key)) != -1:
                    extra_text = f"{extra_text[:index].strip()}\n{extra_text[index + len(full_key) :].strip()}"
        return extra_text

    def prepare_media_response(
        self,
        media_response: MediaServiceResponse,
        media_keys: MediaKeys,
        chosen_url: str,
        chosen_service: type[MediaService],
    ) -> ResponseMessage:
        text = media_response.text or ""

        answer = ""
        if text:
            if not media_response.cache_url and media_response.need_to_wrap_html_tags:
                answer = f"{markdown_wrap_symbols(text)}\n"
            else:
                answer = text

        if extra_text := self._get_extra_text(chosen_url):
            if text != extra_text.strip():
                answer += f"\n{extra_text}\n"

        if self.event.is_from_chat:
            answer += f"\nОт {self.event.sender}"

        source_hostname = str(urlparse(chosen_url).hostname).lstrip("www.")

        if media_keys.spoiler:
            answer = self.bot.get_spoiler_text(answer)

        if not media_response.cache:
            # ToDo: лютый костыль
            if chosen_service == RedditService:
                answer += f"\n\nИсточник: [{source_hostname}]({chosen_url})"
            else:
                answer += f"\nИсточник: {self.bot.get_formatted_url(source_hostname, chosen_url)}"

        answer = answer.strip()

        reply_to = self.event.fwd[0].message.id if self.event.fwd else None

        rmi = ResponseMessageItem(
            text=answer,
            attachments=media_response.attachments,
            disable_web_page_preview=True,
            reply_to=reply_to,
            peer_id=self.event.peer_id,
            message_thread_id=self.event.message_thread_id,
        )

        if media_keys.spoiler:
            rmi.spoiler = True

        # Особенная обработка для reddit markdown
        if chosen_service == RedditService:
            rmi.set_rich_markdown()
            # rmi.set_telegram_markdown_v2()
        else:
            rmi.parse_mode = TelegramParseMode.HTML

        messages = []
        if isinstance(media_response, TikTokPhotoResponse) and media_response.audio:
            audio = ResponseMessageItem(
                attachments=media_response.audio,
                reply_to=reply_to,
                peer_id=self.event.peer_id,
                message_thread_id=self.event.message_thread_id,
            )
            self.bot.send_response_message_item(audio)
            messages.append(audio)
        messages.append(rmi)
        if rmi.attachments and media_response.private_cache and not media_keys.audio_only:
            with media_log_filter.set(self.event.log_filter):
                br = MediaService.send_cached_video(self.bot, rmi, media_response.private_cache)
        else:
            br = self.bot.send_response_message_item(rmi)
        if br.success:
            self.bot.delete_messages(self.event.peer_id, self.event.message.id)
        return ResponseMessage(messages, send=False)

    def _get_source_link(self) -> str:
        """
        Ищет ссылки в присланном тексте
        """

        if self.event.message.command in self.full_names:
            self.has_command_name = True
            if not self.event.message.args and not self.event.fwd:
                raise PWarning("Для работы команды требуются аргументы или пересылаемые сообщения")
        else:
            self.has_command_name = False
        return self.event.get_all_attachments([LinkAttachment])[0].url
