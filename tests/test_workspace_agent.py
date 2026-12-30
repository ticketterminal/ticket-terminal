import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import db
import main
import workspace_agent
import ticket_draft
from workspace_fixture import TempWorkspaces


class Socket:
    async def accept(self): pass
    async def close(self, **kwargs): pass
    async def send_text(self, text): pass
    async def send_bytes(self, text): pass
    async def receive(self): return {"type": "websocket.disconnect"}


class WorkspaceAgentTests(unittest.TestCase):
    def setUp(self):
        self.workspaces = TempWorkspaces().start()
        main.running_processes.clear()

    def tearDown(self):
        main.running_processes.clear()
        self.workspaces.stop()

    def test_title_after_three_exchanges_and_manual_name_survives_save(self):
        key = main.new_workspace_agent_session({"provider": "claude"})["session"]["key"]
        transcript = self.workspaces.root / "title.jsonl"
        messages = [("user", "You are the Ticket Terminal workspace agent"), ("assistant", "Ready."),
                    ("user", "Please investigate the deployment queue."), ("assistant", "Here is a plan."),
                    ("user", "What changed this week?"), ("assistant", "The queue doubled."),
                    ("user", "Check the build timings.")]

        def write_messages():
            transcript.write_text("\n".join(json.dumps({"message": {"role": role, "content": text}})
                                              for role, text in messages) + "\n")

        with patch.object(main, "_workspace_agent_log", return_value=transcript):
            write_messages()
            self.assertIsNone(main._workspace_session_title(key, "claude"))
            messages.append(("assistant", "The build was slower."))
            write_messages()
            self.assertEqual(main._workspace_session_title(key, "claude"), "Investigate the deployment queue")
            self.assertTrue(main.rename_workspace_agent_session(key, "claude", {"title": "Deployment notes"})["ok"])
            self.assertTrue(main.save_workspace_agent_session(key, "claude")["ok"])
            self.assertEqual(main._workspace_session_title(key, "claude"), "Deployment notes")

    def test_delete_legacy_entry_keeps_other_provider_and_saved_session_id(self):
        workspace_agent.update({"claudeSessionId": "claude-chat", "codexSessionId": "codex-chat"})
        key = workspace_agent.KEY
        self.assertTrue(main.rename_workspace_agent_session(key, "claude", {"title": "Old chat"})["ok"])
        self.assertTrue(asyncio.run(main.delete_workspace_agent_session(key, "claude"))["ok"])
        self.assertIsNone(workspace_agent.read(key, "claude"))
        self.assertEqual(workspace_agent.read()["claudeSessionId"], "claude-chat")
        self.assertEqual([row["provider"] for row in workspace_agent.history()], ["codex"])
        self.assertFalse(main.rename_workspace_agent_session(key, "claude", {"title": "Gone"})["ok"])

    def test_ticket_context_is_absent_until_explicitly_shared(self):
        private = main.set_workspace_agent_context({"shareTickets": False, "tickets": [
            {"key": "T-1", "summary": "Secret", "status": "Backlog"},
        ]})
        self.assertNotIn("T-1", private["prompt"])
        self.assertIn("No ticket snapshot was shared", private["prompt"])
        shared = main.set_workspace_agent_context({"shareTickets": True, "tickets": [
            {"key": "T-1", "summary": "Visible work", "status": "Backlog"},
        ]})
        self.assertIn("T-1 [Backlog]: Visible work", shared["prompt"])
        self.assertEqual(workspace_agent.read()["ticketContextCount"], 1)

    def test_workspace_session_is_not_written_as_a_ticket(self):
        db.write({"jiraTickets": {}, "people": {}, "teamOptions": [], "hiddenAssignees": []})
        proc = MagicMock(); proc.poll.return_value = None
        with patch.object(main, "_resolve_agent", return_value=("codex", False)), \
             patch.object(main, "_codex_supports_no_daemon", return_value=False), \
             patch.object(main.pty, "openpty", return_value=(100, 101)), \
             patch.object(main.agent_launch, "set_winsize"), patch.object(main.os, "close"), \
             patch.object(main.subprocess, "Popen", return_value=proc):
            asyncio.run(main.terminal_ws(Socket(), workspace_agent.KEY, "codex"))
        self.assertEqual(db.read()["jiraTickets"], {})
        self.assertTrue(workspace_agent.read()["codexSessionMarker"])
        entry = main.running_processes[main.process_key_for(workspace_agent.KEY, "codex")]
        self.assertIn("workspace agent", entry["draft"].lower())

    def test_latest_structured_ticket_proposal_is_parsed_without_llm_call(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            rows = [
                {"message": {"content": "TICKET_PROPOSAL: {\"summary\":\"First\",\"description\":\"Old\"}"}},
                {"message": {"content": "Done. TICKET_PROPOSAL: {\"summary\":\"Current\",\"description\":\"Why and outcome\",\"type\":\"Story\"}"}},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows))
            proposal = main._proposal_from_transcript(path)
        self.assertEqual(proposal, {"summary": "Current", "description": "Why and outcome", "type": "Story"})

    def test_ticket_draft_fallback_writes_title_and_full_description(self):
        draft = ticket_draft.fallback({
            "request": "Please add automatic ticket promotion.",
            "rationale": "The user should not submit a terminal prompt.",
            "approach": "Ticket Terminal calls Jira itself.",
            "outcome": "The conversation continues on the new ticket.",
        })
        self.assertEqual(draft["summary"], "add automatic ticket promotion")
        self.assertIn("Why\nThe user should not submit", draft["description"])
        self.assertIn("Expected outcome\nThe conversation continues", draft["description"])

    def test_workspace_opening_contract_is_not_mistaken_for_the_ticket_request(self):
        messages = [
            ("user", "You are the Ticket Terminal workspace agent. This conversation may span several tickets."),
            ("assistant", "Understood."),
            ("user", "Analyze why our deployment burn rate increased and define the remediation work."),
        ]
        request = main.agent_activity._story_request(messages, {"summary": "Workspace conversation"})
        self.assertEqual(request, "Analyze why our deployment burn rate increased and define the remediation work.")

    def test_ticket_draft_endpoint_uses_transcript_evidence_without_interactive_prompt(self):
        workspace_agent.update({"claudeSessionId": "session-1"})
        story = {"request": "Build it", "rationale": "Why", "approach": "How", "outcome": "Done"}
        with patch.object(main, "_workspace_agent_log", return_value=Path("/tmp/session.jsonl")), \
             patch.object(main.agent_activity, "read_story", return_value=story), \
             patch.object(main.agent_activity, "read_manager_evidence", return_value={"conversation": []}), \
             patch.object(main.ticket_draft, "generate", return_value={"summary": "Build it", "description": "Full body", "type": "Task"}) as generate:
            result = main.create_workspace_agent_ticket_draft("claude")
        self.assertTrue(result["ok"])
        self.assertEqual(result["draft"]["description"], "Full body")
        generate.assert_called_once()

    def test_confirmed_proposal_creates_in_selected_tracker_and_updates_local_board(self):
        tracker = MagicMock()
        tracker.configured.return_value = True
        tracker.create_ticket.return_value = {"key": "ENG-9", "summary": "New work", "source": "jira"}
        with patch.dict(main.TRACKERS, {"jira": tracker}, clear=True):
            result = main.create_workspace_agent_ticket({
                "source": "jira", "summary": "New work", "description": "Reason", "type": "Task",
            })
        self.assertTrue(result["ok"])
        tracker.create_ticket.assert_called_once_with("New work", "Reason", "Task")
        self.assertEqual(db.read()["jiraTickets"]["ENG-9"]["summary"], "New work")

    def test_create_ticket_moves_the_selected_provider_session_and_live_process(self):
        workspace_agent.update({"claudeSessionId": "session-1"})
        old_key = main.process_key_for(workspace_agent.KEY, "claude")
        live = {"proc": MagicMock(), "master_fd": 12}
        main.running_processes[old_key] = live
        tracker = MagicMock()
        tracker.configured.return_value = True
        tracker.create_ticket.return_value = {"key": "ENG-10", "summary": "Promoted chat", "source": "jira"}
        with patch.dict(main.TRACKERS, {"jira": tracker}, clear=True):
            result = main.create_workspace_agent_ticket({
                "source": "jira", "summary": "Promoted chat", "provider": "claude",
                "moveConversation": True,
            })
        self.assertTrue(result["conversationMoved"])
        self.assertEqual(db.read()["jiraTickets"]["ENG-10"]["claudeSessionId"], "session-1")
        context = db.read()["jiraTickets"]["ENG-10"]["agentPromotionContexts"]["claude"]
        self.assertEqual(context["key"], "ENG-10")
        self.assertEqual(context["summary"], "Promoted chat")
        self.assertIsNone(workspace_agent.read()["claudeSessionId"])
        self.assertNotIn(old_key, main.running_processes)
        self.assertIs(main.running_processes[main.process_key_for("ENG-10", "claude")], live)

    def test_ticket_handoff_context_is_pasted_without_submitting_an_extra_turn(self):
        db.update_ticket("ENG-11", {"key": "ENG-11", "summary": "Aware session"})
        context = {"key": "ENG-11", "summary": "Aware session", "description": "The full Jira body", "url": "https://jira/browse/ENG-11"}
        with patch.object(main.asyncio, "sleep", new=AsyncMock()), patch.object(main.os, "write") as write:
            asyncio.run(main._inject_promotion_context(99, "ENG-11", "claude", context))
        payload = write.call_args.args[1]
        self.assertTrue(payload.startswith(b"\x1b[200~")); self.assertTrue(payload.endswith(b"\x1b[201~"))
        self.assertIn(b"ENG-11: Aware session", payload)
        self.assertNotIn(b"\x1b[201~\r", payload, "handoff context must wait for the user's first submission")

    @patch.dict(main.os.environ, {"WMP_CLAUDE_CHROME": "1"})
    def test_saved_session_reopens_and_promotes_independently_of_a_new_chat(self):
        workspace_agent.update({"claudeSessionId": "legacy"})
        first = main.new_workspace_agent_session({"provider": "claude"})["session"]["key"]
        second = main.new_workspace_agent_session({"provider": "claude"})["session"]["key"]
        workspace_agent.update({"claudeSessionId": "old-chat"}, first)
        workspace_agent.update({"claudeSessionId": "new-chat"}, second)
        self.assertTrue(main.save_workspace_agent_session(first, "claude")["ok"])
        self.assertEqual(workspace_agent.history()[0]["key"], first)
        self.assertIsNone(workspace_agent.read(first, "codex"))

        proc = MagicMock()
        proc.poll.return_value = None
        with patch.object(main, "_resolve_agent", return_value=("claude", False)), \
             patch.object(main, "_claude_session_exists", return_value=True), \
             patch.object(main, "_spawn_agent", return_value=(99, proc)) as spawn:
            asyncio.run(main.terminal_ws(Socket(), first, "claude"))
        self.assertEqual(spawn.call_args.args[0], ["claude", "--chrome", "--resume", "old-chat"])
        tracker = MagicMock()
        tracker.create_ticket.return_value = {"key": "ENG-12", "summary": "Old chat", "source": "jira"}
        payload = {"source": "jira", "summary": "Old chat", "provider": "claude",
                   "session": first, "moveConversation": True}
        with patch.dict(main.TRACKERS, {"jira": tracker}, clear=True):
            result = main.create_workspace_agent_ticket(payload)
            self.assertFalse(main.create_workspace_agent_ticket(payload)["ok"])
        tracker.create_ticket.assert_called_once()
        self.assertEqual(result["ticket"]["claudeSessionId"], "old-chat")
        self.assertIs(main.running_processes[main.process_key_for("ENG-12", "claude")]["proc"], proc)
        self.assertEqual(workspace_agent.read(second)["claudeSessionId"], "new-chat")
        self.assertEqual(workspace_agent.read()["claudeSessionId"], "legacy")
        self.assertNotIn(first, {row["key"] for row in workspace_agent.history()})

    def test_recover_releases_only_selected_process_with_a_saved_transcript(self):
        session = main.new_workspace_agent_session({"provider": "claude"})["session"]["key"]
        workspace_agent.update({"claudeSessionId": "saved-chat"}, session)
        target = main.process_key_for(session, "claude")
        other = main.process_key_for(workspace_agent.KEY, "claude")
        reader = MagicMock()
        socket = MagicMock(close=AsyncMock())
        active = {"reader_task": reader, "ws": socket}
        main.running_processes.update({target: active, other: {"proc": MagicMock()}})
        transcript = self.workspaces.root / "saved-chat.jsonl"
        with patch.object(main, "_workspace_agent_log", return_value=transcript), \
             patch.object(main, "_terminate_process") as terminate:
            self.assertFalse(asyncio.run(main.recover_workspace_agent_session(session, "claude"))["ok"])
            terminate.assert_not_called()
            self.assertIs(main.running_processes[target], active)
            transcript.write_text("{}\n")
            self.assertTrue(asyncio.run(main.recover_workspace_agent_session(session, "claude"))["ok"])
        terminate.assert_called_once_with(target, active, "recovered")
        reader.cancel.assert_called_once()
        socket.close.assert_awaited_once()
        self.assertIn(other, main.running_processes)
        self.assertEqual(workspace_agent.read(session)["claudeSessionId"], "saved-chat")


if __name__ == "__main__":
    unittest.main()
