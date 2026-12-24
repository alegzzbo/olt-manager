"""HTML page routes."""
from flask import Blueprint, render_template, redirect, url_for, session, request
from auth import login_required, refresh_session

pages_bp = Blueprint('pages', __name__)


@pages_bp.get('/login')
def login_page():
    if refresh_session() is not None:
        if session.get('role') == 'installer':
            return redirect(url_for('pages.installer'))
        nxt = request.args.get('next', '')
        # only same-site relative paths (no open redirect)
        if nxt.startswith('/') and not nxt.startswith('//') and '\\' not in nxt:
            return redirect(nxt)
        return redirect(url_for('pages.index'))
    return render_template('login.html')


@pages_bp.get('/')
@login_required
def index():
    if session.get('role') == 'installer':
        return redirect(url_for('pages.installer'))
    return render_template('index.html')


@pages_bp.get('/installer')
@login_required
def installer():
    """Mobile-friendly unconfigured ONU registration page for field installers."""
    return render_template('installer.html')


@pages_bp.get('/myip')
@login_required
def myip():
    """Display user's external IP address and basic geo info."""
    return render_template('myip.html')
