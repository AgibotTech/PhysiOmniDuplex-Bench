"""感知判据（skill: perception_eval）：主说话人归属 / 带说话人的转写 / 描述配对（回合口径）。"""

from agibot.capabilities.evaluation.perception_eval.evaluate import (
    PerceptionEvalTask,
    description_pairs,
    evaluate_addressed,
    evaluate_attribution,
    evaluate_coverage,
    evaluate_transcription,
    gt_in_window,
    gt_text,
    load_turns,
    main_speaker,
    main_speaker_turn,
    speaker_number,
    turn_windows,
)

__all__ = ["PerceptionEvalTask", "description_pairs", "evaluate_addressed",
           "evaluate_attribution", "evaluate_coverage", "evaluate_transcription",
           "gt_in_window", "gt_text", "load_turns", "main_speaker",
           "main_speaker_turn", "speaker_number", "turn_windows"]
