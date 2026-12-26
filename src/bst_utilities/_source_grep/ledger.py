"""Record what went wrong during a run: diagnostics, counters, report and exit status."""

from __future__ import annotations

import sys

from . import adapter
from . import stats as metrics

# Every failure that makes a search incomplete (exit status 2): its counter in
# the statistics and its --report-broken stage. The stage of a load error
# depends on the step that failed, so the caller names it.
FAILURES = {
    "load_errors": None,
    "option_set_errors": "option-set",
    "uncached_elements": "cache",
    "unresolved_elements": "cache",
    "no_digest_elements": "cache",
    "missing_blobs": "cache",
    "mount_errors": "search",
    "traversal_errors": "search",
    "search_errors": "search",
}


class Failure:
    """An error text with the reason --report-broken gives for it."""

    def __init__(self, text, reason):
        self.text = text
        self.reason = reason

    def __str__(self):
        return self.text


class RunLedger:
    """
    The one place a run records failures and derives its exit status.

    `report` is the --report-broken collection, if one was asked for, and
    `project` the toplevel project loaded last, whose option values apply to
    failures that name no option set of their own.
    """

    def __init__(self, report=None):
        self.stats = metrics.new_stats()
        self.report = report
        self.project = None
        self.incomplete = False
        self._fetch_failures = []

    def options(self):
        """The effective option values of the current toplevel project."""
        return adapter.effective_options(self.project) if self.project is not None else {}

    def fail(
        self, counter, message, error, *, stage=None, entries=(), name=None, options=None, count=1
    ):
        """
        Record a failure: print `message`, count it, and report `error` for
        element `name`, or for every element record in `entries`.
        """
        stage = stage or FAILURES[counter]
        self.incomplete = True
        self.stats[counter] += count
        print(message, file=sys.stderr)
        if entries:
            self.record_entries(stage, entries, error)
        else:
            self.record(stage, name, error, options)

    def record(self, stage, name, error, options=None):
        """Add to --report-broken only; for gaps that do not fail the search."""
        if self.report is None:
            return
        options = options or self.options()
        if stage == "fetch":
            self._fetch_failures.append((name, options))
        elif stage == "cache" and (name, options) in self._fetch_failures:
            return  # Uncached because its fetch failed, which is reported already.
        self.report.add(stage, name, error, options)

    def record_entries(self, stage, entries, error):
        """record() for element records, in every option set that reached them."""
        if self.report is None:
            return
        for entry in entries:
            for options in entry.get("option_sets") or [None]:
                self.record(stage, entry["label"], error, options)

    def exit_status(self):
        if self.incomplete:
            return 2
        return 0 if self.stats["results"] > 0 else 1
