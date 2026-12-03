"""The shared speech section and per-channel segmentation settings."""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from odsod_daemon.lib import inference


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threshold: float = Field(default=0.5, gt=0, le=1)
    neg_threshold: float = Field(default=0.35, ge=0, le=1)
    # Re-cut 2026-12-03 (ADR-0012): 1.5 s keeps a breath inside one utterance;
    # 0.5 s cut half the speech into clips under 3 s with no context.
    min_silence_ms: float = Field(default=1500, gt=0)
    min_speech_ms: float = Field(default=250, ge=0)
    pad_start_ms: float = Field(default=300, ge=0)
    pad_end_ms: float = Field(default=400, ge=0)
    max_s: float = Field(default=28, gt=0, le=28)
    idle_close_s: float = Field(default=3, gt=0)
    energy_floor_dbfs: float = -65

    @model_validator(mode="after")
    def thresholds(self):
        if self.neg_threshold > self.threshold:
            raise ValueError("neg_threshold must not exceed threshold")
        return self


class Segmentation(Settings):
    mic: dict[str, float] = Field(default_factory=dict)
    sys: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def overrides(self):
        for channel in ("mic", "sys"):
            self.for_channel(channel)
        return self

    def for_channel(self, channel: str) -> Settings:
        base = self.model_dump(exclude={"mic", "sys"})
        return Settings.model_validate(base | getattr(self, channel))


class Ambient(BaseModel):
    language: str = "auto"
    languages: list[str] = Field(default_factory=lambda: ["sv", "en"])
    fallback_language: str = "sv"
    # Backtest 2026-11-28 (ADR-0012): the gate matches the Whisper defaults,
    # and clips under 3 s get no glossary prompt. None turns a knob off.
    no_speech_max: float | None = Field(default=0.6, ge=0, le=1)
    logprob_min: float | None = -1.0
    prompt_min_s: float | None = Field(default=3.0, gt=0)
    # Bench 2026-12-03 (ADR-0012): beam search writes better text on clips
    # from 3 s at ~6% more time, and invents more on shorter ones. None or a
    # clip under beam_min_s keeps greedy decoding. Dictation is on Parakeet.
    beam_size: int | None = Field(default=5, ge=1)
    beam_min_s: float = Field(default=3.0, ge=0)


class Dictation(BaseModel):
    presence_threshold: float = Field(default=0.3, ge=0, le=1)
    presence_min_ms: float = Field(default=150, ge=0)
    entropy_thold: float = 2.8
    logprob_thold: float = -1.25
    timeout_s: float = Field(default=8, gt=0)
    cleanup_timeout_ms: float = Field(default=1000, gt=0)


class Parakeet(BaseModel):
    """The CPU speech-to-text server for dictation (ADR-0022)."""

    enabled: bool = False
    listen: list[str] = Field(default_factory=lambda: ["127.0.0.1"], min_length=1)
    port: int = Field(default=8180, ge=1, le=65535)
    threads: int = Field(default=8, ge=1)

    @field_validator("listen")
    @classmethod
    def _private(cls, value: list[str]) -> list[str]:
        for address in value:
            inference.check_url(f"http://{address}")
        return value


class Speech(BaseModel):
    backend: str = Field(default="whisper", pattern=r"^[a-zA-Z0-9_-]+$")
    prompt_languages: list[str] = Field(default_factory=lambda: ["Swedish", "English"])
    segmentation: Segmentation = Field(default_factory=Segmentation)
    ambient: Ambient = Field(default_factory=Ambient)
    dictation: Dictation = Field(default_factory=Dictation)
    parakeet: Parakeet = Field(default_factory=Parakeet)
    glossary_prompt_chars: int = Field(default=800, ge=0)
    attempts: int = Field(default=3, ge=1)
    phantoms: list[str] = Field(
        default_factory=lambda: [
            "Thanks for watching",
            "Thank you for watching",
            "Tack för att du tittade",
            "Tack för att du tittade på den här videon",
            "Tack för att ni tittade på den här videon",
            "Tack för att ni har tittat på den här videon",
            "and many more",
            "and many others",
            "and so on",
            "and more",
            "and others",
            "and",
            "and the rest of the team",
            "och så vidare",
            "the rest of the crew",
            "the rest of the staff",
            "Subtitles by the Amara.org community",
        ]
    )
