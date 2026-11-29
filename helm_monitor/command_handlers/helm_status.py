"""
HELM Monitor — /helm command handler.
Returns live spend status from SQLite.
"""

from .. import repository, report_builder


def handle_helm_command(chat_id: str) -> str:
    """Build and return the /helm status report.

    HELM-258: a status read never writes (``create=False``), and the report
    carries a visible warning when the DB is not writable by this process —
    the proxy's OpenRouter spend tracking is then silently off, and the old
    report would have shown a confident $0.00.
    """
    state = repository.get_today_state(create=False)
    top = repository.get_top_spend_contributors(limit=3)
    last = repository.get_last_request()
    report = report_builder.build_helm_status(state, top, last)
    problem = repository.db_write_check()
    if problem:
        report += "\n\n" + report_builder.build_db_write_warning(problem)
    return report
