"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import intake, locator, projection, recheck, semantics, verify


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    recheck.setup(db)


ACTIONS = {
    'stage-telegraph-circular': intake.stage,
    'publish-telegraph-index': projection.project,
    'resolve-telegraph-origin': locator.search,
    'check-code-epoch-coverage': verify.run,
    'record-telegram-lookup': locator.keep,
    'show-office-epochs': semantics.office_coverage,
    'list-retired-offices': semantics.find_retired_offices,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
    'publication-omissions': projection.omissions,
    'source-history': projection.timeline,
    'publication-coverage': projection.coverage_by_edition,
    'browse-source-scope': locator.browse,
    'read-reading-trace': locator.trace_details,
    'replay-reading-trace': locator.replay,
    'review-reading-trace': locator.review,
    'compare-lookup-window': locator.lookup_window,
    'open-reading-traces': locator.open_traces,
    'read-integrity-report': verify.inspect,
    'compare-integrity-reports': verify.compare,
    'list-integrity-reports': verify.listings,
    'open-repair-case': verify.open_case,
    'resolve-repair-case': verify.finish_case,
    'track-recurring-findings': verify.recurring_issues,
    'register-lookup-slip': recheck.register_slip,
    'record-late-reroute': recheck.record_late_reroute,
    'recheck-lookup-batch': recheck.recheck,
    'read-recheck-receipt': recheck.read_receipt,
    'read-lookup-slip': recheck.slip_status,
}

REPLAY_ACTIONS = set()
