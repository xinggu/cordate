"""Scientific templates built from native states, roles and optional ordinary tools."""

from pathlib import Path


def _template(name):
    bundled = Path(__file__).parent / "templates" / name
    source = Path(__file__).resolve().parents[3] / "examples" / name
    return source if source.is_dir() else bundled


def danus_template():
    return _template("danus")


def pharos_template():
    return _template("pharos")


def pharos_simple_template():
    return _template("pharos-simple")


def paper_simplification_template():
    return _template("paper-simplification")


def paper_handoffs_template():
    return _template("paper-handoffs")


def xean_template():
    return _template("xean")


def virtual_lab_template():
    return _template("virtual_lab")


def storm_template():
    return _template("storm")


def sciagents_template():
    return _template("sciagents")


def aletheia_template():
    return _template("aletheia")


def software_team_template():
    return _template("software_team")


def film_crew_template():
    return _template("film_crew")


def public_opinion_template():
    return _template("public_opinion")
