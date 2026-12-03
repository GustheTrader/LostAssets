"""California unclaimed-property freshness pipeline.

The weekly job reads the State Controller bulk-download catalog, upserts
properties by property_id, and writes a human review report. It does not
file claims, contact owners, or send outreach.
"""

__all__ = ["run_job"]


def __getattr__(name: str):
    if name == "run_job":
        from ca_freshness.job import run_job

        return run_job
    raise AttributeError(name)
