from __future__ import annotations

from app.services.ai_service import AIService, OpenAI

YANDEX_AI_BASE_URL = "https://ai.api.cloud.yandex.net/v1"


class YandexAIService(AIService):
    """Text/structured-data provider using Yandex Cloud's Responses API."""

    provider_label = "YandexGPT"
    configuration_hint = "Не указаны YANDEX_API_KEY и YANDEX_FOLDER_ID."

    @property
    def enabled(self) -> bool:
        return bool(self.settings.yandex_api_key and self.settings.yandex_folder_id and OpenAI is not None)

    @property
    def model_name(self) -> str:
        return f"yandex/{self.settings.yandex_model}"

    @property
    def api_model(self) -> str:
        return f"gpt://{self.settings.yandex_folder_id}/{self.settings.yandex_model}"

    def _get_client(self):
        if self._client is None:
            self._client = OpenAI(
                api_key=self.settings.yandex_api_key,
                base_url=YANDEX_AI_BASE_URL,
                project=self.settings.yandex_folder_id,
                timeout=45.0,
                max_retries=0,
            )
        return self._client
