from pathlib import Path

from rumiaxis.core.session import SessionTree


def test_branching_and_jsonl_persistence(tmp_path: Path):
    path = tmp_path / "sess.jsonl"
    tree = SessionTree(path=path)
    n1 = tree.append("user", {"role": "user", "content": "görev"})
    n2 = tree.append("assistant", {"role": "assistant", "content": "yanlış yol"})

    # n1'e geri sar ve başarısız dalın özetini yeni dala ekle
    summary_node = tree.checkout(n1.node_id, branch_summary="ilk deneme başarısız oldu")
    n3 = tree.append("assistant", {"role": "assistant", "content": "doğru yol"})

    # Eski dal (n2) silinmeden saklanır, ancak aktif yolda görünmez
    assert n2.node_id in tree.nodes
    active_ids = [n.node_id for n in tree.active_path()]
    assert active_ids == [n1.node_id, summary_node.node_id, n3.node_id]

    # Diskten yeniden yükleme tutarlılığı
    reloaded = SessionTree(path=path)
    assert len(reloaded.nodes) == 4
    assert [m["content"] for m in reloaded.messages()][-1] == "doğru yol"
