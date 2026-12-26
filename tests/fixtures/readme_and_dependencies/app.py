import flask


def page(title):
    return f"<h1>{title}</h1>"


def make_app():
    return flask.Flask(__name__)
