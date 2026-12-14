# SPDX-License-Identifier: AGPL-3.0-only
"""英文意图规则（2026-11-28，英文支持）。

和 test_dialog.py 的中文用例一条对一条：挂断最先判、否决先于批准、批准只在有待
决策时才算、否定词一票否决批准。英文多出来的几条也在这里：整句匹配（长句里的
bye / status 不算）、没听清就再问（UNCLEAR）、口头选项、口头开关。
"""

from __future__ import annotations

import pytest

from voice_gateway.dialog import (
    DialogRouter,
    Intent,
    classify,
    decision_announcement,
    decision_confirmation,
    finish_report,
    hotkey_help_for,
    normalize_en,
    parse_choice_en,
    render_announcement,
)
from voice_gateway.taskclient import PendingAnnouncement, PendingDecision, SpokenReply

from test_dialog import FakeClient


def en(text: str, **kwargs):
    return classify(text, lang="en", **kwargs)


class TestNormalize:
    def test_case_punctuation_and_apostrophes(self):
        assert normalize_en("  Don’t   APPROVE that!! ") == "dont approve that"
        assert normalize_en("Yes.") == "yes"
        assert normalize_en("auto-approve, ON?") == "auto approve on"


class TestClassifyHangupEn:
    @pytest.mark.parametrize(
        "text", ["Goodbye.", "Bye!", "Hang up", "OK thanks, bye.", "That's all for now.", "End the call"]
    )
    def test_hangup_phrases(self, text):
        assert en(text).intent is Intent.HANGUP

    def test_hangup_wins_over_decisions(self):
        """想结束时不该再被别的规则截住（中文：「帮我看看日志，算了先这样」）。"""
        assert en("Okay, goodbye", awaiting_confirmation=True).intent is Intent.HANGUP

    def test_a_sentence_that_mentions_goodbye_is_a_task(self):
        decision = en("Add a goodbye message when the app exits")
        assert decision.intent is Intent.DISPATCH

    def test_dont_hang_up_neither_hangs_up_nor_dispatches(self):
        decision = en("Please don't hang up.")
        assert decision.intent is Intent.DISPATCH
        assert decision.instruction == ""


class TestClassifyStatusEn:
    @pytest.mark.parametrize(
        "text",
        ["What's the status?", "Progress?", "How's it going?", "What are you working on?",
         "Are you done yet?", "Any updates?", "So what's happening now?"],
    )
    def test_status_phrases(self, text):
        assert en(text).intent is Intent.STATUS

    @pytest.mark.parametrize(
        "text", ["Add a progress bar to the upload page", "Show the status code in the log"]
    )
    def test_status_words_inside_an_instruction_are_a_task(self, text):
        assert en(text).intent is Intent.DISPATCH


class TestClassifyConfirmationEn:
    @pytest.mark.parametrize(
        "text", ["Yes.", "Yeah, go ahead!", "OK", "Sure", "Approve it", "Continue", "Do it"]
    )
    def test_approve_only_when_awaiting(self, text):
        assert en(text, awaiting_confirmation=True).intent is Intent.APPROVE
        # 没有待确认任务时，同样的话是派活而不是放行 —— 这是安全边界
        assert en(text, awaiting_confirmation=False).intent is Intent.DISPATCH

    @pytest.mark.parametrize(
        "text", ["No.", "Nope", "Cancel", "Stop!", "Deny", "Never mind", "Not yet", "Forget it"]
    )
    def test_deny_only_when_awaiting(self, text):
        assert en(text, awaiting_confirmation=True).intent is Intent.DENY

    @pytest.mark.parametrize(
        "text",
        ["Don't approve that", "Do not allow it", "Don't continue", "No, don't do it",
         "Not yet, okay?", "Stop, don't proceed", "Nope, not okay", "DON'T GO AHEAD"],
    )
    def test_denial_is_never_read_as_approval(self, text):
        """安全关键：这些说法里都嵌着肯定词（approve / allow / continue / okay / go ahead）。"""
        assert en(text, awaiting_confirmation=True).intent is Intent.DENY

    @pytest.mark.parametrize(
        "text", ["I'm not sure, okay?", "I can't say yes", "No problem", "Not sure, go ahead?"]
    )
    def test_approval_with_a_negation_is_asked_again(self, text):
        """肯定词 + 否定词、又没命中否决说法：不猜，UNCLEAR（再问一遍），绝不批准。"""
        assert en(text, awaiting_confirmation=True).intent is Intent.UNCLEAR

    @pytest.mark.parametrize(
        "text", ["Approval tests are failing, fix them", "Look at yesterday's commits", "Fix the cancelled orders page"]
    )
    def test_no_fuzzy_matching(self, text):
        """approve / yes / cancel 只认整词：approval、yesterday、cancelled 都不算。"""
        assert en(text, awaiting_confirmation=True).intent is Intent.DISPATCH


class TestClassifyChoiceEn:
    @pytest.mark.parametrize(
        ("text", "index"),
        [("Option two", 2), ("The second one.", 2), ("2", 2), ("number 3", 3), ("first", 1),
         ("um, two please", 2), ("Pick option 1", 1)],
    )
    def test_spoken_option(self, text, index):
        decision = en(text, awaiting_confirmation=True, choice_options=3)
        assert decision.intent is Intent.CHOOSE
        assert decision.choice_index == index

    @pytest.mark.parametrize("text", ["Option two or three", "The first or the second one"])
    def test_two_options_at_once_is_unclear(self, text):
        assert en(text, awaiting_confirmation=True, choice_options=3).intent is Intent.UNCLEAR

    def test_negated_option_is_not_chosen(self):
        assert en("No, not option two", awaiting_confirmation=True, choice_options=3).intent is Intent.DENY

    def test_options_only_count_when_a_choice_is_pending(self):
        assert en("Option two", awaiting_confirmation=True, choice_options=0).intent is not Intent.CHOOSE
        assert en("Option two").intent is Intent.DISPATCH

    def test_numbers_inside_a_sentence_are_not_options(self):
        assert parse_choice_en(normalize_en("change two files")) is None


class TestClassifySwitchesEn:
    @pytest.mark.parametrize(
        ("text", "intent", "enable"),
        [("Turn on auto approve", Intent.AUTO, True), ("auto-approve off", Intent.AUTO, False),
         ("Disable auto approval", Intent.AUTO, False), ("Please turn off plan mode", Intent.PLAN, False),
         ("Enable plan mode", Intent.PLAN, True)],
    )
    def test_explicit_switches(self, text, intent, enable):
        decision = en(text)
        assert decision.intent is intent
        assert decision.enable is enable

    @pytest.mark.parametrize(
        "text", ["Don't turn on auto approve", "Turn it on", "Add a toggle to turn on auto approve"]
    )
    def test_vague_or_negated_switches_are_not_switches(self, text):
        assert en(text).intent is Intent.DISPATCH


class TestClassifyReadsEn:
    def test_repeat(self):
        assert en("Could you say that again?").intent is Intent.REPEAT

    def test_read_plan(self):
        assert en("Read me the full plan").intent is Intent.READ_PLAN


class TestClassifyDispatchEn:
    def test_instruction_is_passed_through_verbatim(self):
        text = "  Add a section about Tailscale to the deploy docs.  "
        decision = en(text)
        assert decision.intent is Intent.DISPATCH
        assert decision.instruction == text.strip()

    def test_empty_input(self):
        assert en("  ...  ").intent is Intent.DISPATCH
        assert en("  ...  ").instruction == ""

    def test_chinese_rules_are_untouched_by_default(self):
        """不传 lang 就是中文那套：英文的 yes 不是批准，中文的「可以」照旧是。"""
        assert classify("yes", awaiting_confirmation=True).intent is Intent.DISPATCH
        assert classify("可以", awaiting_confirmation=True).intent is Intent.APPROVE


def _router(client, **kwargs) -> DialogRouter:
    router = DialogRouter(client, "1000", **kwargs)
    router.lang = "en"
    return router


class TestRouterEn:
    async def test_approval_targets_the_pending_task(self):
        client = FakeClient()
        router = _router(client)
        router.expect_confirmation("t-42")
        await router("Yes, go ahead.")
        assert client.approved == ["t-42"]
        assert router.pending_task_id is None

    async def test_denial_targets_the_pending_task(self):
        client = FakeClient()
        router = _router(client)
        router.expect_confirmation("t-42")
        await router("No, don't do that.")
        assert client.denied == ["t-42"]

    async def test_unclear_keeps_the_request_and_asks_again(self):
        client = FakeClient()
        router = _router(client)
        router.expect_confirmation("t-42")
        reply = await router("I'm not sure, okay?")
        assert client.approved == [] and client.denied == []
        assert router.pending_task_id == "t-42"
        assert "yes or no" in reply

    async def test_yes_without_a_pending_task_becomes_a_task(self):
        client = FakeClient()
        await _router(client)("Yes")
        assert client.approved == []
        assert client.dispatched == [("Yes", "1000")]

    async def test_hangup_reply_is_english(self):
        router = _router(FakeClient())
        reply = await router("Goodbye")
        assert router.should_hang_up is True
        assert reply == "OK, call me if you need anything."

    async def test_backend_failure_is_spoken_in_english(self):
        reply = await _router(FakeClient(fail=True))("Fix the tests")
        assert reply == "Sorry, I can't reach the task service on your Mac. Try again in a moment."

    async def test_app_path_voice_never_decides_or_switches(self):
        """App 路径的老规矩英文照旧：说出口的「yes」不批准，「turn on auto approve」不碰开关。"""
        client = FakeClient(waiting=["t-1"])
        router = _router(client, voice_decisions=False)
        await router.arm()
        await router("Yes, approve it")
        await router("Turn on auto approve")
        assert client.approved == [] and client.auto_toggles == 0

    async def test_app_path_waiting_reply_is_english(self):
        client = FakeClient(waiting=["t-1"])
        router = _router(client, voice_decisions=False)
        router.awaiting_decision = lambda: True
        reply = await router("Fix the tests")
        assert client.dispatched == []
        assert reply.startswith("A task is waiting for your approval")

    async def test_spoken_auto_on_when_already_on_does_not_toggle(self):
        client = FakeClient()
        client.auto_enabled_flag = True
        reply = await _router(client)("Turn on auto approve")
        assert client.auto_toggles == 0
        assert reply == "Auto-approve is already on."

    async def test_spoken_auto_off_toggles_when_on(self):
        client = FakeClient()
        client.auto_enabled_flag = True
        reply = await _router(client)("Turn off auto approve")
        assert client.auto_toggles == 1
        assert reply == "OK, auto-approve is off."

    async def test_spoken_switch_with_unknown_state_does_nothing(self):
        """查不到现在开没开就不切（切了可能正好反着来）。"""

        class NoProbe(FakeClient):
            auto_enabled = None  # type: ignore[assignment]

        client = NoProbe()
        reply = await _router(client)("Turn on auto approve")
        assert client.auto_toggles == 0
        assert "can't check" in reply

    async def test_spoken_choice(self):
        class ChoiceClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.chosen = []

            async def pending_decision(self):
                return PendingDecision(
                    kind="choice", task_id="t-1", prompt="Which one?", options=("A", "B"), count=1
                )

            async def choose(self, task_id, index):
                self.chosen.append((task_id, index))
                return SpokenReply(spoken="OK.", task_id=task_id, status="running")

        client = ChoiceClient()
        router = _router(client)
        await router.arm()
        await router("The second one")
        assert client.chosen == [("t-1", 2)]

    async def test_unbound_key_is_explained_in_english(self):
        reply = await _router(FakeClient()).handle_dtmf("9")
        assert reply.startswith("That key isn't assigned.")


class TestAnnouncementsEn:
    def test_report_sign_off(self):
        assert finish_report("All tests pass.", "en") == "All tests pass. End of report."
        assert finish_report("All tests pass. End of report.", "en") == "All tests pass. End of report."
        assert finish_report("", "en") == "End of report."

    def test_app_confirm_prompt(self):
        from voice_gateway.dialog import APP_DECISION_HELP

        item = PendingAnnouncement(
            task_id="t-1", status="needs_confirm", announcement="Shall I delete it?", instruction="x"
        )
        script = render_announcement(item, confirm_help=APP_DECISION_HELP, lang="en")
        assert script == (
            "Shall I delete it? Press 1 to approve, 2 to deny, or 5 to auto-approve from now on. End of report."
        )

    def test_choice_reads_every_key(self):
        decision = PendingDecision(kind="choice", task_id="t", prompt="Which DB?", options=("Postgres", "SQLite"), count=1)
        text = decision_announcement(decision, lang="en")
        assert text == "Which DB? press 1 for Postgres, press 2 for SQLite, or 0 to repeat. End of report."
        assert hotkey_help_for(decision, "en") == "press 1 for Postgres, press 2 for SQLite, 0 to repeat, star to hang up."

    def test_plan_prompt(self):
        decision = PendingDecision(kind="plan", task_id="t", prompt="Refactor the parser.", options=(), count=1)
        assert decision_announcement(decision, sign_off=False, lang="en").startswith("The plan is ready. Refactor")

    def test_decision_confirmations(self):
        assert decision_confirmation("allow", "en") == "OK, approved. Carrying on."
        assert decision_confirmation("deny", "en") == "OK, I won't do that. Waiting for your next instruction."
        assert decision_confirmation(None, "en") == "OK, that request has been handled."
        assert decision_confirmation("cancel", "en") is None

    def test_chinese_defaults_are_byte_identical(self):
        item = PendingAnnouncement(
            task_id="t-1", status="needs_confirm", announcement="要我删掉它吗？", instruction="x"
        )
        from voice_gateway.dialog import APP_DECISION_HELP

        assert render_announcement(item, confirm_help=APP_DECISION_HELP) == (
            "要我删掉它吗？ 按 1 批准，按 2 拒绝，按 5 以后都自动批准。 汇报完毕。"
        )
        assert decision_confirmation("allow") == "好，批准了，继续干活。"
