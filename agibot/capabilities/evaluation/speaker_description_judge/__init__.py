"""说话人描述判分：模型描述与金标是不是同一个人（skill: speaker_description_judge）。"""

from agibot.capabilities.evaluation.speaker_description_judge.judge import (
    RUBRIC_VERSION,
    SAME_PERSON_MIN_SCORE,
    SpeakerDescriptionJudgeError,
    SpeakerDescriptionJudgeTask,
)

__all__ = ["RUBRIC_VERSION", "SAME_PERSON_MIN_SCORE", "SpeakerDescriptionJudgeError",
           "SpeakerDescriptionJudgeTask"]
