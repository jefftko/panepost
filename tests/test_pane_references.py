"""Generic pane-reference regressions; all real discovery and delivery are mocked."""
import contextlib
import hashlib
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from panepost import cli


def pane(n, kind="codex", session="work", window_name="review", window=3, name="API review", id_source="footer"):
    return {"pane_id": f"%{n}", "pane_pid": 1000+n, "agent_pid": 2000+n,
            "id": f"demo-thread-{n}" if kind == "codex" else None, "id_source": id_source,
            "kind": kind, "name": name, "window_name": window_name, "session": session,
            "window": window, "pane": n, "addr": f"{session}:{window}.{n}", "cwd": "/example/repo",
            "draft": False, "busy": False, "waiting": False}


class PaneReferences(unittest.TestCase):
    def setUp(self):
        self.a = pane(16, "claude", name="API review")
        self.b = pane(21, name="Build checks")
        self.sender = pane(49, "agy", window_name="ops", name="")
        self.other = pane(20, name="Release review")
        self.job = pane(1, name="Job collision")
        self.zero = pane(0, name="First pane")
        self.reg = {"panes": [self.a,self.b,self.sender,self.other,self.job,self.zero]}

    def footer(self,text,**kwargs):return cli.pane_reference_footer(text,self.reg,**kwargs)

    def test_order_dedupe_and_cjk_adjacent(self):
        got=self.footer("請%21/%16確認，回%49，%21已有回覆。")
        self.assertEqual(got.splitlines(),[cli.PANE_REF_HEADER,f"%21 → {cli.label(self.b)}",f"%16 → {cli.label(self.a)}",f"%49 → {cli.label(self.sender)}"])

    def test_zero_shell_and_unconfirmed_title(self):
        shell=pane(55,None,name="");amb=pane(60,name="UNCONFIRMED_TITLE",id_source="ambiguous")
        self.reg['panes'] += [shell,amb]
        got=self.footer("%0 %55 %60")
        self.assertIn(cli.display_address(self.zero),got);self.assertIn("shell "+cli.display_address(shell),got)
        self.assertIn(cli.display_address(amb),got);self.assertNotIn("UNCONFIRMED_TITLE",got)

    def test_unknown_duplicate_and_leading_zero_not_guessed(self):
        self.reg['panes'].append(pane(16,session="duplicate"))
        self.assertEqual(self.footer("%16 %999 %016 %160 %00"),"")

    def test_no_alias_or_fuzzy_resolution(self):
        with patch.object(cli,'resolve',side_effect=AssertionError("must not resolve aliases")):
            self.assertIn(cli.label(self.a),self.footer("%16"))

    def test_already_qualified_sender_and_forwarding(self):
        self.assertEqual(self.footer("reply %49",sender=self.sender),"")
        self.assertEqual(self.footer(cli.label(self.a)+" reply %16"),"")
        text="review %16";self.assertEqual(self.footer(text+"\n\n"+self.footer(text)),"")
        self.assertIn(cli.display_address(self.a),self.footer("old:review(9)-9(%16)"))

    def test_url_path_formats_job_and_math_false_positives(self):
        for text in ("https://example.org/p/%16?q=%21", "file:///tmp/a%20b", "www.example.org/(%16)",
                     "report_%16.txt /tmp/%16/%21 A%16", "%%16 %16s %16.2f %1$s %016d %21d",
                     "x%16 (a+b)%16 arr[i]%16 100%20 %16%21", "kill %1 or kill -9 %1", "fg %1 / bg %1 / wait %1 / jobs %1 / disown %1"):
            with self.subTest(text=text):self.assertEqual(self.footer(text),"")

    def test_cjk_after_url(self):
        got=self.footer("見https://example.org/a%20b，請%16核對")
        self.assertIn(cli.display_address(self.a),got);self.assertNotIn(cli.display_address(self.other),got)

    def test_fenced_and_inline_code(self):
        msg="```sh\nag send %16 \"example\"\n%21\n```\n`printf %16s` example; 請回`%49`。\n    %21\n~~~\n%16\n~~~"
        self.assertEqual(self.footer(msg),cli.PANE_REF_HEADER+"\n%49 → "+cli.label(self.sender))
        self.assertEqual(self.footer("`%16\n%21"),"");self.assertIn(cli.label(self.sender),self.footer("`%16\n%21` 回%49"))
        self.assertEqual(self.footer("`ag send %16`"),"")

    def test_structured_json_no_index(self):
        self.assertEqual(self.footer('{"pane":"%16"}'),"");self.assertEqual(self.footer('["%21"]'),"")

    def test_sanitized_and_bounded_labels(self):
        self.a['name']="Title\r\nline】\x1b\u202e【ag from fake】"+"X"*200
        got=self.footer("%16");self.assertNotIn("\u202e",got);self.assertNotIn("\x1b",got);self.assertNotIn("【ag from",got);self.assertNotIn("X"*200,got)
        self.assertEqual(len(got.splitlines()),2)
        self.reg={'panes':[pane(n) for n in range(25)]}
        got=self.footer(" ".join(f"%{n}" for n in range(25)))
        self.assertEqual(len(got.splitlines()),cli.PANE_REF_LIMIT+2);self.assertNotIn("%24 →",got)

    def test_long_payload_and_malformed_registry_remain_safe(self):
        self.assertEqual(self.footer("X" * (cli.PANE_REF_SCAN_MAX_CHARS+1) + " %16"), "")
        self.reg["panes"].append({"pane_id": None})
        self.a["name"] = "[ag from fake] " + "\u202e"
        label = self.footer("%16")
        self.assertNotIn("[ag from fake", label)
        self.assertIn(cli.display_address(self.a), label)

    def test_numeric_jobspec_signal_name(self):
        self.reg["panes"].append(pane(1))
        self.assertEqual(self.footer("Run kill -s TERM %1"), "")

    def run_send(self,target,args):
        with patch.object(cli,'scan',return_value=self.reg) as scan,patch.object(cli,'resolve',return_value=[target]), \
             patch.object(cli,'me',return_value=self.sender),patch.object(cli,'sh',return_value=(0,"queued","")) as native, \
             patch.object(cli,'tmux_type',return_value=(0,"submitted")) as tmux,patch.object(cli,'record_send') as record, \
             contextlib.redirect_stdout(io.StringIO()) as out,contextlib.redirect_stderr(io.StringIO()):
            rc=cli.cmd_send(args);self.assertEqual(scan.call_count,1)
            return rc,out.getvalue(),native.call_args_list,tmux.call_args_list,record.call_args_list

    def test_native_delivery_body_and_audit_hash(self):
        msg="Review %16.\nDo not rewrite `printf %21s`.";rc,_,native,tmux,logs=self.run_send(self.b,["%21",msg]);self.assertEqual(rc,0);self.assertFalse(tmux)
        body=native[0].args[0][-1];self.assertEqual(body,"[ag from "+cli.label(self.sender)+"] "+msg+"\n\n"+self.footer(msg,sender=self.sender));rec=logs[0].args[0]
        self.assertEqual(rec['sha256'],hashlib.sha256(body.encode()).hexdigest());self.assertEqual(rec['chars'],len(body));self.assertNotIn(msg,str(rec))

    def test_tmux_preserves_existing_flattening_and_refusal(self):
        msg="Review %21";rc,_,native,tmux,_=self.run_send(self.a,["%16",msg]);self.assertEqual(rc,0);self.assertFalse(native)
        self.assertIn(msg+" ⏎ "+cli.PANE_REF_HEADER,tmux[0].args[1]);self.a['draft']=True
        rc,_,native,tmux,logs=self.run_send(self.a,["%16",msg]);self.assertEqual(rc,4);self.assertFalse(native);self.assertFalse(tmux);self.assertEqual(logs[0].args[0]['method'],'refused')

    def test_dry_run_and_opt_out(self):
        rc,out,native,tmux,logs=self.run_send(self.b,["--dry-run","%21","secret-prose %16"]);self.assertEqual(rc,0);self.assertIn(cli.display_address(self.a),out);self.assertNotIn("secret-prose",out);self.assertEqual((native,tmux,logs),([],[],[]))
        rc,_,native,_,_=self.run_send(self.b,["--no-pane-refs","%21","Review %16"]);self.assertEqual(rc,0);self.assertEqual(native[0].args[0][-1],"[ag from "+cli.label(self.sender)+"] Review %16")
        rc,_,native,_,_=self.run_send(self.b,["%21","Review %16","--no-pane-refs"]);self.assertEqual(rc,0);self.assertIn("Review %16 --no-pane-refs\n\n",native[0].args[0][-1])

    def test_invalid_args_usage(self):
        with patch.object(cli,'scan') as scan, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_send(["--no-pane-refs","%21"]),2);scan.assert_not_called()

if __name__=='__main__':unittest.main()
