"""Central module registry for the Nexora AI workspace.

This is a product catalog, not a claim that every module is implemented.
Keep status values honest until each module has working routes, UI, tests and
security review.
"""
NEXOR_MODULES = [
    {"id": "chat", "name": "NEXOR Chat", "category": "AI assistant", "status": "planned", "description": "General-purpose conversational assistant."},
    {"id": "study", "name": "NEXOR Study", "category": "Learning", "status": "planned", "description": "Study plans, quizzes, flashcards and explanations."},
    {"id": "coder", "name": "NEXOR Coder", "category": "Development", "status": "in_progress", "description": "Multi-language code review, debugging and a future isolated code runner."},
    {"id": "research", "name": "NEXOR Research", "category": "Research", "status": "planned", "description": "Research workflows with source-backed answers."},
    {"id": "creator", "name": "NEXOR Creator", "category": "Creation", "status": "planned", "description": "Writing, image and creative production workflows."},
    {"id": "career", "name": "NEXOR Career", "category": "Career", "status": "planned", "description": "Resume, interview and career preparation tools."},
    {"id": "finance", "name": "NEXOR Finance", "category": "Planning", "status": "planned", "description": "Personal budgeting and financial organization tools."},
    {"id": "wellness", "name": "NEXOR Wellness", "category": "Wellbeing", "status": "planned", "description": "General wellness information and habit support."},
    {"id": "daily", "name": "NEXOR Daily", "category": "Productivity", "status": "planned", "description": "Tasks, routines and daily planning."},
    {"id": "voice", "name": "NEXOR Voice", "category": "Voice", "status": "planned", "description": "Voice-first interaction and accessibility workflows."},
]


def get_public_modules():
    """Return safe, serializable module metadata for the public workspace."""
    return [dict(module) for module in NEXOR_MODULES]
