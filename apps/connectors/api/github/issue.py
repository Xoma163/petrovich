import re
from datetime import UTC, datetime

from apps.bot.models import Profile
from apps.connectors.api.github.github import GithubAPI


class GithubIssueAPI(GithubAPI):
    USER_PK_RE = re.compile(r"^Ишю от пользователя [^\r\n]* \(id=([0-9]+)\)\r?$", re.MULTILINE)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.id: str = ""
        self.number: str = ""
        self.title: str = ""
        self.labels: list[str] = []
        self.body: str = ""
        self.assignee: str = ""

        self.remote_url: str = ""
        self.created_at: datetime | None = None
        self.state_reason: str | None = None
        self.author: Profile | None = None

    def parse_response(self, response: dict):
        self.id = response["id"]
        self.number = response["number"]
        self.title = response["title"]
        self.labels = [x["name"] for x in response["labels"]]
        self.body = response["body"] or ""
        assignees = response.get("assignees") or []
        assignee = assignees[0] if assignees else response.get("assignee")
        self.assignee = assignee["login"] if assignee else ""
        self.remote_url = response["html_url"]
        self.created_at = datetime.strptime(response["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        self.state_reason = response["state_reason"]

        self.author = None
        match = self.USER_PK_RE.findall(self.body)
        if match:
            profile_pk = match[-1]
            try:
                self.author = Profile.objects.get(pk=profile_pk)
            except Profile.DoesNotExist:
                self.author = None

    def get_from_github(self):
        response = self._request_json(
            self.requests.get,
            f"{self.ISSUES_URL}/{self.number}",
            f"Не удалось найти issue с id {self.number} на github",
        )
        self.parse_response(response)

    def create_in_github(self):
        """Создание issue."""

        issue_data = {
            "title": self.title,
            "body": self.body,
            "assignees": [self.assignee] if self.assignee else [],
            "labels": self.labels,
        }

        response = self._request_json(
            self.requests.post, self.ISSUES_URL, "Проблема с созданием issue на github", json=issue_data
        )
        self.remote_url = response["html_url"]

    def add_comment(self, comment: str):
        """Добавление комментария."""

        self._request_json(
            self.requests.post,
            f"{self.ISSUES_URL}/{self.number}/comments",
            "Проблема с созданием комментария на github",
            json={"body": comment},
        )

    def delete_in_github(self) -> dict:
        issue_data = {"state": "closed", "labels": self.labels + ["Не пофикшу"]}
        return self._request_json(
            self.requests.patch,
            f"{self.ISSUES_URL}/{self.number}",
            "Проблема с закрытием issue на github",
            json=issue_data,
        )

    def get_all_labels(self) -> list[str]:
        r = self._request_json(self.requests.get, self.LABELS_URL, "Не удалось получить метки GitHub")
        return [x["name"] for x in r]

    @property
    def state_reason_is_not_planned(self) -> bool:
        return self.state_reason == "not_planned"
