import datetime
import threading

from crontab import CronTab
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections

from apps.shared.utils.utils import localize_datetime
from petrovich.settings import TIME_ZONE


class Command(BaseCommand):
    def handle(self, *args, **options):
        schedule = [
            # Проверка на др
            # ScheduleItem("0 10 * * *", "check_birthday"),
            # Проверка оповещений
            ScheduleItem("*/1 * * * *", "check_notify"),
            # Удаление сущностей которые должны быть удалены со временем
            ScheduleItem("0 9 * * *", "auto_delete"),
        ]

        dt_now = localize_datetime(datetime.datetime.now(datetime.UTC), TIME_ZONE).replace(second=0, microsecond=0)

        threads = []
        for item in schedule:
            # Берём прошедшие события но в пределах 1 минуты
            if item.cron.previous(dt_now) != -60:
                continue
            thread = threading.Thread(target=self._run_command_in_thread, args=(item.command,))
            threads.append(thread)

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

    @staticmethod
    def _run_command_in_thread(command: str):
        close_old_connections()
        try:
            call_command(command)
        finally:
            connections.close_all()


class ScheduleItem:
    def __init__(self, cron: str, command: str):
        self.cron = CronTab(cron)
        self.command = command
