"""The check text listing a plan's resource changes, grouped by action and cut to GitHub's limit."""

from __future__ import annotations

from typing import Any

from app.domains.runs import check_text


def change(address: str, action: str, **fields: Any) -> dict[str, Any]:
    """One stored resource change, as `summarise_plan` writes it."""
    return {"address": address, "action": action, "importing": False, "previous_address": ""} | fields


def test_changes_are_grouped_by_action_with_replace_and_destroy_first():
    """Every changed address is listed with its symbol, under its action's heading, in gating order."""
    text = check_text.render(
        "Pull request #7 at abc1234",
        [
            change("aws_s3_bucket.new", "create"),
            change("aws_iam_role.edited", "update"),
            change("aws_db_instance.main", "replace"),
            change("aws_sqs_queue.old", "delete"),
            change("aws_s3_bucket.same", "no-op"),
            change("data.aws_caller_identity.me", "read"),
        ],
    )
    assert text == (
        "Pull request #7 at abc1234\n\n"
        "### Replace (1)\n\n- `-/+ aws_db_instance.main`\n\n"
        "### Destroy (1)\n\n- `- aws_sqs_queue.old`\n\n"
        "### Update (1)\n\n- `~ aws_iam_role.edited`\n\n"
        "### Create (1)\n\n- `+ aws_s3_bucket.new`"
    )


def test_imports_and_moves_are_listed_on_their_own_unless_they_also_change():
    """A bare import or move gets its own section; one that also changes is listed under that action."""
    text = check_text.render(
        "",
        [
            change("aws_s3_bucket.adopted", "no-op", importing=True),
            change("aws_s3_bucket.renamed", "no-op", previous_address="aws_s3_bucket.old"),
            change("aws_s3_bucket.both", "update", importing=True, previous_address="aws_s3_bucket.was"),
        ],
    )
    assert text == (
        "### Update (1)\n\n- `~ aws_s3_bucket.both`, moved from `aws_s3_bucket.was`, imported\n\n"
        "### Import (1)\n\n- `aws_s3_bucket.adopted`\n\n"
        "### Move (1)\n\n- `aws_s3_bucket.old` moved to `aws_s3_bucket.renamed`"
    )


def test_a_plan_with_nothing_to_list_keeps_only_the_message():
    """No changes leaves the message, and no message either leaves no text."""
    assert check_text.render("Push of abc to main", [change("a.b", "no-op")]) == "Push of abc to main"
    assert check_text.render("", []) is None


def test_a_long_list_is_cut_to_the_limit_with_a_count_of_what_it_left_out():
    """The text never passes the limit, and the trailer counts every change not listed."""
    changes = [change(f"aws_s3_bucket.b{index:05d}", "delete") for index in range(5000)]
    text = check_text.render("Pull request #7 at abc1234", changes)
    assert text is not None
    assert len(text) <= check_text.GITHUB_TEXT_LIMIT
    shown = text.count("\n- ")
    assert 0 < shown < 5000
    assert text.endswith(f"... and {5000 - shown} more, see the run page.")
    assert text.count("### Destroy (5000)") == 1


def test_a_backtick_in_an_address_cannot_break_out_of_its_code_span():
    """A for_each key carrying backticks is fenced with a longer run of them."""
    assert check_text.code('aws_s3_bucket.b["a`b"]') == '``aws_s3_bucket.b["a`b"]``'
    assert check_text.code("`edge") == "`` `edge ``"
