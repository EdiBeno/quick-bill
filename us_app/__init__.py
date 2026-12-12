from flask import Blueprint

us_bp = Blueprint("us_app", __name__)

from . import routes  # noqa: E402, F401
