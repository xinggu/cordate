import unittest

from cordate.runtime.live_output import BLOCK, PAGE_BLOCKS, LiveOutputs


def texts(page):
    return {item["id"]: "".join(item["blocks"]) for item in page["items"]}


class LiveOutputTests(unittest.TestCase):
    def apply_page(self, retained, page):
        if page["reset"]:
            retained.clear()
        self.assertLessEqual(sum(len(item["blocks"]) for item in page["items"]), PAGE_BLOCKS)
        for item in page["items"]:
            blocks = retained.setdefault(item["id"], [])
            self.assertLessEqual(item["from"], len(blocks))
            blocks[item["from"]:] = item["blocks"]

    def test_paged_output_finishes_the_original_pass_then_includes_later_changes(self):
        live = LiveOutputs()
        live.started("i", "r")
        self.assertFalse(live.page("i", "r", paged=True)["more"])
        self.assertNotIn("more", live.page("i", "r"))
        source = "证🙂" * (BLOCK * (PAGE_BLOCKS + 8) // 2) + "初"
        live.write("i", "r", "a", source, append=True)
        live.write("i", "r", "b", "draft")
        live.write("i", "r", "c", "initial")
        view = live.page("i", "r", paged=True)
        self.assertTrue(view["reset"] and view["more"])
        retained = {}
        self.apply_page(retained, view)
        self.assertEqual(PAGE_BLOCKS, len(retained["a"]))
        live.write("i", "r", "a", "的尾部", append=True)
        live.write("i", "r", "b", "replacement")
        live.write("i", "r", "c", "")
        live.write("i", "r", "d", "new output")
        view = live.page("i", "r", view["cursor"], paged=True)
        self.assertFalse(view["reset"])
        self.assertTrue(view["more"])
        self.assertEqual([("a",PAGE_BLOCKS)], [(item["id"],item["from"]) for item in view["items"]])
        self.apply_page(retained, view)
        view = live.page("i", "r", view["cursor"], paged=True)
        self.assertFalse(view["more"] or view["reset"])
        self.assertEqual({"a":0, "b":1, "c":2, "d":3},
                         {item["id"]:item["position"] for item in view["items"]})
        self.apply_page(retained, view)
        self.assertEqual({"a":source+"的尾部", "b":"replacement", "c":"", "d":"new output"},
                         {key:"".join(value) for key, value in retained.items()})
        self.assertEqual([], live.page("i", "r", view["cursor"], paged=True)["items"])

    def test_paged_correction_and_replacement_retry_preserve_the_exact_tail(self):
        live = LiveOutputs(max_chars=BLOCK*(PAGE_BLOCKS+6))
        live.started("i", "r")
        first = "a"*(BLOCK*(PAGE_BLOCKS+3))
        live.write("i", "r", "a", first)
        view = live.page("i", "r", paged=True)
        retained = {}
        self.apply_page(retained, view)
        # Clipping the retained prefix during the pass replaces the original item.
        suffix = "🙂"*(BLOCK*5)
        live.write("i", "r", "a", suffix, append=True)
        self.assertTrue(live.page("i", "r")["partial"])
        for _ in range(4):
            view = live.page("i", "r", view["cursor"], paged=True)
            self.apply_page(retained, view)
            if not view["more"]:
                break
        self.assertFalse(view["more"])
        self.assertEqual(texts(live.page("i", "r")), {key:"".join(value) for key, value in retained.items()})
        final = "终"*(BLOCK*(PAGE_BLOCKS+3))
        live.write("i", "r", "terminal", final, final=True)
        view = live.page("i", "r", view["cursor"], paged=True)
        self.assertTrue(view["reset"] and view["final"])
        self.apply_page(retained, view)
        second = live.page("i", "r", view["cursor"], paged=True)
        self.assertEqual(second, live.page("i", "r", view["cursor"], paged=True))
        self.assertFalse(second["reset"] or second["more"] or second["partial"])
        self.apply_page(retained, second)
        self.assertEqual({"a":final}, {key:"".join(value) for key, value in retained.items()})

    def test_poll_resumes_by_block_across_interleaved_items_and_corrections(self):
        live = LiveOutputs()
        live.started("i","r")
        live.write("i","r","a","甲"*BLOCK+"🙂",append=True)
        live.write("i","r","b","draft")
        first = live.page("i","r")
        self.assertTrue(first["reset"])
        self.assertFalse(first["partial"])
        live.write("i","r","a","乙",append=True)
        live.write("i","r","b","")
        patch = live.page("i","r",first["cursor"])
        self.assertFalse(patch["reset"])
        self.assertEqual([("a",1,["🙂乙"]),("b",0,[])],[(r["id"],r["from"],r["blocks"]) for r in patch["items"]])
        self.assertEqual([],live.page("i","r",patch["cursor"])["items"])
        self.assertEqual({"a":"甲"*BLOCK+"🙂乙","b":""},texts(live.page("i","r")))
        live.write("i","r","answer","verified",final=True)
        final = live.page("i",None,patch["cursor"])
        self.assertTrue(final["reset"] and final["final"])
        self.assertEqual({"answer":"verified"},texts(final))
        self.assertIsNone(live.page("somebody-else","r",final["cursor"]))

    def test_bounded_memory_eviction_and_node_restart_tell_readers_about_missing_text(self):
        live = LiveOutputs(max_chars=10,max_items=2,max_runs=2)
        live.started("i","r")
        live.write("i","r","a","123456789012345")
        clipped = live.page("i","r")
        self.assertTrue(clipped["partial"])
        self.assertEqual("6789012345",texts(clipped)["a"])
        live.write("i","r","a","ok")
        self.assertFalse(live.page("i","r")["partial"])
        for i in range(3):
            live.write("i","r",str(i),"z")
        latest = live.page("i","r",clipped["cursor"])
        self.assertTrue(latest["reset"] and latest["partial"])
        self.assertEqual(["1","2"],list(texts(latest)))
        live.started("j","s")
        live.write("j","s","a","x"*10)
        self.assertIsNone(live.page("i","r"))
        live.write("i","r","a","tail",append=True)
        restored = live.page("i","r",clipped["cursor"])
        self.assertTrue(restored["reset"] and restored["partial"])
        self.assertLessEqual(live.size,10)
        restart = LiveOutputs()
        self.assertIsNone(restart.page("i","r",restored["cursor"]))
        restart.write("i","r","a","after restart",append=True)
        self.assertTrue(restart.page("i","r",restored["cursor"])["partial"])

    def test_unchanged_final_snapshot_and_silent_executions_do_not_resend_or_evict_text(self):
        live = LiveOutputs(max_runs=2)
        live.started("i","r")
        answer = "证🙂"*20000
        for i in range(0,len(answer),47):
            live.write("i","r","answer",answer[i:i+47],append=True)
        first = live.page("i","r")
        for i in range(50):
            live.started("other",str(i))
        live.write("i","r","answer",answer)
        live.write("i","r","answer",answer,final=True)
        self.assertEqual(answer,texts(live.page("i",None))["answer"])
        unchanged = live.page("i","r",first["cursor"])
        self.assertTrue(unchanged["final"])
        self.assertEqual([],unchanged["items"])
