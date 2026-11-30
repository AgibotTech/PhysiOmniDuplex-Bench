"""`--batch` 是 RUNBOOK 写进约定的参数：每个子命令（短名与长名）都要接受它并落到
`output/<batch>/` 下，不能静默落到 `output/` 根下。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agibot.runstore.layout import resolve_run_dir  # noqa: E402


class TestResolveRunDir:
    def test_without_batch_lands_in_the_output_root(self):
        path = resolve_run_dir("fdb135_omni", "20261122_0451")
        assert path.parent.name == "output"
        assert path.name == "fdb135_omni_20261122_0451"

    def test_with_batch_lands_under_the_batch_directory(self):
        path = resolve_run_dir("fdb135_omni", "20261122_0451", batch="perception_fdb_20261122")
        assert path.parent.parent.name == "output"
        assert path.parent.name == "perception_fdb_20261122"
        assert path.name == "fdb135_omni_20261122_0451"

    def test_resume_with_the_same_triple_hits_the_same_directory(self):
        first = resolve_run_dir("n", "20261122_0451", batch="b")
        again = resolve_run_dir("n", "20261122_0451", batch="b")
        assert first == again


class TestCliDeclaresBatch:
    """CLI 真能解析 `--batch`：参数只在 `add_run_arguments` 里声明一次，五个处理器共用。"""

    def test_every_capability_command_accepts_batch(self):
        from agibot.cli.parser import build_parser

        parser = build_parser()
        for argv in (["full_duplex_bench", "--case-spec", "data/cases/fdb", "--batch", "b"],
                     ["perception_bench", "--cases-root", "x", "--batch", "b"],
                     ["scene_response_bench", "--batch", "b"]):
            args = parser.parse_args(argv)
            assert args.batch == "b", argv
