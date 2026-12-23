import json
import os
import re
import secrets
from datetime import datetime, timezone
from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, session
from flask_login import LoginManager, UserMixin, current_user, login_user, logout_user, login_required
from flask_sqlalchemy import SQLAlchemy
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.security import generate_password_hash, check_password_hash
from ai_mentor import ai_configured, ai_company, ai_name, analyze_with_ai, chat_with_ai, friendly_error
from nexor_modules import get_public_modules

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024  # 64 KB request limit
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or secrets.token_hex(32)
database_url = os.getenv("DATABASE_URL", "sqlite:///nexora_local.db")
# Use the installed Psycopg 3 driver for PostgreSQL URLs.
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(os.getenv("RENDER") or os.getenv("FLASK_ENV") == "production")

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to access that page."
login_manager.login_message_category = "info"
limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(254), unique=True, index=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method="scrypt")

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


from premium import premium_bp, init_premium
from premium_extras import extras_bp, init_extras
from ast3d import explain_syntax_error, init_ast3d, too_long_message
init_ast3d(app, limiter)

init_premium(app, db, User)
app.register_blueprint(premium_bp)
init_extras(app, db)
app.register_blueprint(extras_bp)


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


@app.context_processor
def inject_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["_csrf_token"], "nexor_modules": get_public_modules()}


@app.before_request
def enforce_csrf_for_sensitive_posts():
    protected_endpoints = {
        "signup", "login", "logout", "premium.create_order", "premium.verify",
        "premium.resume_preview", "premium.resume_save", "premium.resume_download",
        "extras.theme_generate", "extras.community_post", "mentor", "mentor_chat",
    }
    if request.method == "POST" and request.endpoint in protected_endpoints:
        expected = session.get("_csrf_token", "")
        supplied = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        import hmac
        if not expected or not supplied or not hmac.compare_digest(expected, supplied):
            if request.path.startswith("/api/") or request.endpoint.startswith(("premium.", "extras.")):
                return jsonify(error="Your session expired. Refresh the page and try again."), 400
            flash("Your form session expired. Please try again.", "error")
            return redirect(request.referrer or url_for("home"))


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


@app.before_request
def ensure_database_tables():
    # Create tables if needed. Render's DATABASE_URL should point to PostgreSQL in production.
    if not getattr(app, "_tables_checked", False):
        with app.app_context():
            db.create_all()
        app._tables_checked = True


MAX_FREE_REQUESTS_PER_SESSION = 8
MAX_TEXT_LENGTH = 12000
SUPPORTED_LANGUAGES = {"Python", "Java", "C", "C++", "JavaScript", "TypeScript", "HTML", "CSS", "SQL", "C#", "PHP", "Go", "Rust", "Kotlin", "Swift"}


def analyze_locally(code: str, question: str, mode: str, language: str = "Python") -> dict:
    """Static offline guidance. Never executes submitted code."""
    import ast
    language = language if language in SUPPORTED_LANGUAGES else "Python"
    if language != "Python":
        pairs = {"(": ")", "[": "]", "{": "}"}
        closing = {value: key for key, value in pairs.items()}
        stack = []
        quote = None
        escaped = False
        for line_no, line in enumerate(code.splitlines(), 1):
            for char in line:
                if quote:
                    if escaped: escaped = False
                    elif char == "\\\\": escaped = True
                    elif char == quote: quote = None
                    continue
                if char in ("'", '"', "`"): quote = char
                elif char in pairs: stack.append((char, line_no))
                elif char in closing:
                    if not stack or stack[-1][0] != closing[char]:
                        return {"headline": f"{language} structure check", "syntax": f"Possible unmatched closing delimiter {char!r} on line {line_no}. This lightweight check is not a compiler.", "hints": ["Check the matching opening bracket or brace."], "diagnostics": [f"Unmatched closing delimiter on line {line_no}."], "examples": [], "next_steps": [f"Verify this code with the official {language} compiler, interpreter, or linter."], "question": question.strip(), "offline": True, "ai_enabled": False, "message": f"Offline structural check for {language}; code was not executed."}
                    stack.pop()
        diagnostics = []
        hints = ["Check imports, variable names, types, and edge cases using the language's own tooling."]
        if stack: diagnostics.append(f"Possible unclosed {stack[-1][0]!r} opened on line {stack[-1][1]}.")
        if quote: diagnostics.append("Possible unclosed string literal.")

        # Conservative cross-language runtime check: a variable assigned numeric zero
        # and then used as a divisor is a high-confidence division-by-zero risk.
        import re
        zero_vars = set(re.findall(
            r"(?m)^\\s*(?:(?:const|let|var|final|int|long|float|double|short|byte|unsigned)\\s+)*([A-Za-z_]\\w*)\\s*(?::\\s*(?:number|int|float|double|long))?\\s*=\\s*0(?:[.][0]+)?\\s*;?\\s*(?://.*)?$",
            code
        ))
        division_by_zero = bool(re.search(r"/\\s*0(?:[.][0]+)?\\b", code))
        divisor_var = next((name for name in zero_vars if re.search(r"/\\s*" + re.escape(name) + r"\\b", code)), None)
        if division_by_zero or divisor_var:
            line_no = 1
            lines = code.splitlines()
            for idx, line in enumerate(lines, 1):
                if (division_by_zero and re.search(r"/\\s*0(?:[.][0]+)?\\b", line)) or (divisor_var and re.search(r"/\\s*" + re.escape(divisor_var) + r"\\b", line)):
                    line_no = idx
                    break
            target = "0" if division_by_zero else divisor_var
            diagnostics.append(f"Likely runtime error on line {line_no}: division by zero ({target}). In Java this throws ArithmeticException; in C/C++ it is undefined behavior; in JavaScript it may produce Infinity or NaN.")
            hints.insert(0, f"Check the divisor before dividing. Ensure {target} is non-zero, or handle the zero case explicitly.")
        if not diagnostics:
            diagnostics.append("No high-confidence issue found by the lightweight offline checks. This is not a compiler and may miss runtime or logic bugs.")
        return {"headline": f"{language} code review (offline)", "syntax": f"No obvious bracket or quote mismatch found. This is not a full {language} syntax check.", "hints": hints, "diagnostics": diagnostics[:5], "examples": [], "next_steps": [f"Use the official {language} compiler, interpreter, or linter to verify syntax.", "Test normal, boundary, and invalid inputs."], "question": question.strip() or "No extra question supplied.", "offline": True, "ai_enabled": False, "message": f"Free offline mode: lightweight structure and selected runtime-risk checks for {language}. No code is executed."}

    hints = []

    try:
        ast.parse(code, filename="<submitted-code>", mode="exec")
        syntax_note = "Python syntax check passed. This does not guarantee the program will run correctly."
    except SyntaxError as exc:
        syntax_note = (
            f"Syntax error on line {exc.lineno or '?'}: {exc.msg}. "
            "Check this line and the line above for missing colons, brackets, quotes, or indentation."
        )
        if exc.text:
            hints.append(f"Problem line: {exc.text.strip()}")
        friendly = explain_syntax_error(code, exc)
        if not friendly.startswith("Fix the syntax error first"):
            hints.insert(0, friendly)

    def add_hint(message):
        if message not in hints:
            hints.append(message)

    try:
        tree = ast.parse(code, filename="<submitted-code>", mode="exec")
    except SyntaxError:
        tree = None

    if tree is not None:
        loaded = set()
        stored = set()
        functions = set()
        classes = set()
        has_input = has_print = has_open = has_sleep = False
        has_loop = has_for = has_if = has_comparison = False
        has_try = has_bare_except = has_sort = False
        has_return = has_function = False

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    loaded.add(node.id)
                elif isinstance(node.ctx, (ast.Store, ast.Param)):
                    stored.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.add(node.name)
                has_function = True
            elif isinstance(node, ast.ClassDef):
                classes.add(node.name)
            elif isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else ""
                )
                has_input = has_input or name == "input"
                has_print = has_print or name == "print"
                has_open = has_open or name == "open"
                has_sleep = has_sleep or name == "sleep"
                has_sort = has_sort or name in {"sort", "sorted"}
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                has_loop = True
                has_for = has_for or isinstance(node, (ast.For, ast.AsyncFor))
            elif isinstance(node, ast.If):
                has_if = True
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                has_try = True
                if any(handler.type is None for handler in node.handlers):
                    has_bare_except = True
            elif isinstance(node, ast.Compare):
                has_comparison = True
            elif isinstance(node, ast.Return):
                has_return = True

        if has_input:
            add_hint("input() always returns text. For numeric calculations, convert it with int() or float(), and handle invalid input if needed.")
        if has_loop and has_input:
            add_hint("If a loop asks for input repeatedly, check that its exit condition can actually become true.")
        if has_for:
            add_hint("For-loops iterate over items in a sequence. Check that the sequence contains the values you expect and consider what happens when it is empty.")
        if has_print:
            add_hint("print() displays values. If output is unexpected, print intermediate variables to trace where it changes.")
        if has_if and not has_comparison:
            add_hint("Review your if conditions: use == for equality checks, and use = only when assigning a value.")
        if has_try and has_bare_except:
            add_hint("A bare except catches almost every exception and can hide the real problem. Prefer a specific exception such as ValueError.")
        if has_open:
            add_hint("When opening a file, use a with open(path, encoding='utf-8') as file block so it closes automatically.")
        if has_sleep:
            add_hint("sleep() pauses the program; ensure the relevant module is imported and avoid long pauses in interactive apps.")
        if has_sort:
            add_hint("Remember: list.sort() changes a list in place and returns None; sorted(items) returns a new sorted list.")
        if has_function and not has_return and "return" in code:
            add_hint("Check whether every function path returns a value. A function without a return statement returns None.")
        builtins = set(dir(__builtins__)) if not isinstance(__builtins__, dict) else set(__builtins__.keys())
        known = stored | functions | classes | builtins | {"self", "cls"}
        suspicious = sorted(name for name in loaded - known if name.isidentifier() and not name.startswith("__"))
        if len(suspicious) == 1 and stored:
            add_hint(f"{suspicious[0]} is used but is not assigned or defined in this snippet. Check its spelling and where it is created.")
        if not hints:
            add_hint("No obvious issue was detected by the local checks. Try a normal input, an edge case, and an invalid input to test the logic.")

    q = question.lower()
    if any(word in q for word in ("error", "traceback", "exception", "crash", "fail", "bug")):
        add_hint("For a runtime error, read the last line of the traceback first; it usually names the exception and its message.")
    if any(word in q for word in ("explain", "meaning", "what does", "how does")):
        add_hint("To understand this snippet, identify its inputs, the operations it performs, and the values it outputs.")
    if any(word in q for word in ("slow", "optimize", "efficient", "faster")):
        add_hint("Measure or profile the slow part before optimizing, and keep a small test to confirm the result stays correct.")
    if any(word in q for word in ("list", "index", "last item", "out of range")):
        add_hint("Python list indexes start at 0. The last item is items[-1], while items[len(items)] is out of range.")
    if any(word in q for word in ("loop", "iterate", "repeat")):
        add_hint("For loops are useful when iterating over items; while loops are useful when repeating until a condition changes.")

    diagnostics = []
    if syntax_note.startswith("Syntax error"):
        diagnostics.append(syntax_note)
    if tree is not None:
        if re.search(r"\binput\s*\(", code) and re.search(r"\b(?:int|float)\s*\(\s*input\s*\(", code) is None:
            diagnostics.append("Potential type issue: input() returns a string. Convert it to int() or float() before doing numeric arithmetic.")
        if re.search(r"\bexcept\s*:", code):
            diagnostics.append("Broad exception handling: bare except can hide unexpected errors. Catch the specific exception you expect.")
        if re.search(r"\bwhile\s+True\s*:", code) and not re.search(r"\bbreak\b", code):
            diagnostics.append("Possible infinite loop: while True has no visible break in this snippet. Make sure there is a clear exit path.")
        if re.search(r"\b\w+\.sort\s*\(", code) and re.search(r"=\s*\w+\.sort\s*\(", code):
            diagnostics.append("Common sorting bug: list.sort() returns None. Use sorted(items) if you need a new sorted list.")
        if re.search(r"\b\w+\s*\[\s*len\s*\(\s*\w+\s*\)\s*\]", code):
            diagnostics.append("Possible index error: a list's last valid index is len(items) - 1. Use items[-1] for the last item.")
    if not diagnostics:
        diagnostics.append("No high-confidence issue found by the offline checks. Static analysis cannot detect every runtime or logic bug.")

    examples = []
    if tree is not None:
        if re.search(r"\bprint\s*\(", code):
            examples.append({
                "title": "How print() works",
                "code": 'name = "Mina"\nprint("Hello", name)',
                "result": "Hello Mina",
                "explanation": "print() displays the values you pass to it. Multiple values are separated by a space by default."
            })
        if re.search(r"\binput\s*\(", code):
            examples.append({
                "title": "Convert input before maths",
                "code": 'age_text = "18"\nage = int(age_text)\nprint(age + 1)',
                "result": "19",
                "explanation": "Text such as \"18\" must be converted to an integer before numeric addition. This example uses a fixed string so it does not wait for keyboard input."
            })
        if re.search(r"\bfor\b|\bwhile\b", code):
            examples.append({
                "title": "Trace a loop",
                "code": "for number in range(3):\n    print(number)",
                "result": "0\n1\n2",
                "explanation": "range(3) produces 0, 1, and 2. The loop body runs once for each value."
            })
        if re.search(r"\bif\b", code):
            examples.append({
                "title": "An if condition",
                "code": "score = 75\nif score >= 50:\n    print('Pass')",
                "result": "Pass",
                "explanation": "Python checks the condition. Because 75 is greater than or equal to 50, the indented block runs."
            })
    if not examples:
        examples.append({
            "title": "A tiny example",
            "code": "total = 2 + 3\nprint(total)",
            "result": "5",
            "explanation": "Python calculates the expression on the right side of =, stores the value in total, then print() displays it."
        })

    if mode == "debug":
        headline = "Offline debugging guide"
        next_steps = [
            "Read the last line of the traceback and note the exception type and message.",
            "Reproduce the issue with the smallest input that still fails.",
            "Check variable values and types just before the failing line.",
            "Change one thing at a time and rerun the same test.",
        ]
    elif mode == "explain":
        headline = "Offline code explanation"
        next_steps = [
            "Mark the inputs, decisions, loops, and outputs as you read from top to bottom.",
            "Trace one example by hand and record important variable values after each step.",
            "For each function, identify its arguments, return value, and side effects.",
        ]
    elif mode == "improve":
        headline = "Offline improvement ideas"
        next_steps = [
            "Use descriptive names and split repeated work into small functions.",
            "Handle empty and invalid input, not just the normal case.",
            "Add tests for a normal case, an edge case, and an invalid case.",
            "Optimize only after you know the program is correct.",
        ]
    else:
        headline = "Learning hints (offline)"
        next_steps = [
            "Predict what the code should do before testing it.",
            "Try one normal input, one edge case, and one invalid input.",
            "Change one thing at a time and note why the change helps.",
        ]

    return {
        "headline": headline,
        "syntax": syntax_note,
        "hints": hints[:6],
        "diagnostics": diagnostics[:5],
        "examples": examples[:4],
        "next_steps": next_steps,
        "question": question.strip() or "No extra question supplied.",
        "offline": True,
        "ai_enabled": False,
        "message": (
            "Free offline mode: checks Python syntax and common patterns without sending code to an AI provider. "
            "It does not execute your code, and static hints may miss logic or runtime bugs."
        ),
    }

@app.get("/")
def home():
    return render_template("index.html", ai_enabled=ai_configured(), ai_name=ai_name(), ai_company=ai_company())


@app.get("/health")
def health():
    return jsonify(status="ok", app="Nexora AI")


@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def signup():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if not name or len(name) > 80:
            flash("Enter a name between 1 and 80 characters.", "error")
        elif len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            flash("Enter a valid email address.", "error")
        elif len(password) < 12 or len(password) > 128:
            flash("Use a password between 12 and 128 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif User.query.filter_by(email=email).first():
            flash("An account with this email already exists. Try logging in.", "error")
        else:
            user = User(name=name, email=email)
            user.set_password(password)
            try:
                db.session.add(user)
                db.session.commit()
            except Exception:
                db.session.rollback()
                app.logger.exception("Signup failed while saving user.")
                flash("We couldn't create your account right now. Please try again.", "error")
            else:
                session.pop("_csrf_token", None)
                login_user(user, remember=False, fresh=True)
                flash("Account created. Welcome to Nexora AI!", "success")
                return redirect(url_for("dashboard"))
    return render_template("auth.html", page="signup")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first() if email else None
        if user and user.check_password(password):
            session.pop("_csrf_token", None)
            login_user(user, remember=False, fresh=True)
            flash("You're logged in.", "success")
            return redirect(url_for("dashboard"))
        flash("Email or password is incorrect.", "error")
    return render_template("auth.html", page="login")


@app.post("/logout")
@login_required
def logout():
    logout_user()
    session.clear()
    flash("You've been logged out.", "success")
    return redirect(url_for("home"))


@app.get("/dashboard")
@login_required
def dashboard():
    from premium import plan_overview
    return render_template("dashboard.html", plan=plan_overview(current_user), ai_enabled=ai_configured(), ai_name=ai_name())


def _ai_gate():
    """Shared checks for AI routes. Returns (error_response_or_None, premium_flag)."""
    if not current_user.is_authenticated:
        return (jsonify(error="Log in or create an account to use the AI Mentor. Offline checks remain free.",
                        login_required=True), 401), False
    from premium import check_and_count_usage, is_premium
    allowed, message = check_and_count_usage(current_user)
    if not allowed:
        return (jsonify(error=message, limit_reached=True, upgrade_url=url_for("home") + "#premium"), 429), False
    return None, is_premium(current_user)


@app.post("/api/mentor")
@limiter.limit("30 per minute")
def mentor():
    payload = request.get_json(silent=True) or {}
    raw_code = str(payload.get("code", ""))
    if len(raw_code) > MAX_TEXT_LENGTH:
        return jsonify(error=too_long_message(len(raw_code))), 400
    code = raw_code
    question = str(payload.get("question", ""))[:2000]
    language = str(payload.get("language", "Python"))[:30]
    if language == "Auto Detect": language = "Python"
    if language not in SUPPORTED_LANGUAGES:
        return jsonify(error="Choose a supported programming language."), 400
    mode = str(payload.get("mode", "hint"))
    if not code.strip():
        return jsonify(error="Paste some code first."), 400
    if mode not in {"hint", "debug", "explain", "improve"}:
        mode = "hint"

    ai_requested = ai_configured()
    premium = False
    if ai_requested:
        blocked, premium = _ai_gate()
        if blocked:
            return blocked

    local_result = analyze_locally(code, question, mode, language)
    result = analyze_with_ai(code, question, mode, local_result, premium, language=language)

    if ai_requested:
        from premium import plan_overview, refund_usage
        if not result.get("ai_enabled"):
            refund_usage(current_user)          # AI failed: the learner keeps their free request
        info = plan_overview(current_user)
        result["premium"] = info["premium"]
        result["remaining_today"] = info["remaining_today"]
        result["usage_limit"] = None if info["premium"] else info["daily_limit"]
    return jsonify(result)


@app.post("/api/mentor/chat")
@limiter.limit("20 per minute")
def mentor_chat():
    if not ai_configured():
        return jsonify(error="AI chat is not switched on yet. The offline checker still works."), 503
    payload = request.get_json(silent=True) or {}
    raw_code = str(payload.get("code", ""))
    if len(raw_code) > MAX_TEXT_LENGTH:
        return jsonify(error=too_long_message(len(raw_code))), 400
    code = raw_code
    message = str(payload.get("message", "")).strip()[:2000]
    language = str(payload.get("language", "Python"))[:30]
    if language not in SUPPORTED_LANGUAGES:
        return jsonify(error="Choose a supported programming language."), 400
    history = payload.get("history") if isinstance(payload.get("history"), list) else []
    mode = str(payload.get("mode", "hint"))
    if not code.strip() or not message:
        return jsonify(error="Analyze some code first, then ask your question."), 400

    blocked, premium = _ai_gate()
    if blocked:
        return blocked

    import ast
    if language == "Python":
        try:
            ast.parse(code)
            syntax_note = "passed"
        except SyntaxError as exc:
            syntax_note = f"error on line {exc.lineno or '?'}: {exc.msg}"
        except (ValueError, RecursionError, MemoryError):
            syntax_note = "could not be parsed"
    else:
        syntax_note = f"lightweight structural check only; no full {language} compiler is configured"

    from premium import plan_overview, refund_usage
    try:
        reply = chat_with_ai(code, history, message, syntax_note, premium, mode, language=language)
    except Exception as exc:
        app.logger.warning("AI chat failed: %s", exc.__class__.__name__)   # class name only, never user code
        refund_usage(current_user)
        text, status = friendly_error(exc)
        return jsonify(error=text), status
    info = plan_overview(current_user)
    return jsonify(reply=reply, premium=info["premium"], remaining_today=info["remaining_today"])


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="Request is too large. Please keep the submitted code under 12,000 characters."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
