# SKILLS.md

Repeatable workflows for contributors and AI coding agents working in `PicadoLabs/ai-model-router`.

## 1. Add a New Provider Adapter

1. **Implement the adapter** in `backend/app/providers/<name>_provider.py`:
   - Subclass `ModelProvider` from `backend/app/providers/base.py`.
   - Implement the async methods: `generate`, `stream`, and `check_health`.
   - Read credentials from `get_settings()` in `backend/app/config/settings.py` (never hardcode secrets).
2. **Register the provider** in `backend/app/providers/registry.py`.
3. **Add tests** in `backend/tests/` mocking upstream HTTP calls.
4. **Verify**: run `pytest -v`.

## 2. Add or Modify Routing Rules

1. **Edit rule evaluation** in `backend/app/router/rules_engine.py`.
   - Reuse `compare_numeric()` for numeric conditions (`<`, `<=`, `>`, `>=`, `==`, `!=`).
   - Handle invalid inputs cleanly without crashing the request pipeline.
2. **Wire new actions** (if needed) in `backend/app/router/engine.py` inside `route_request()`.
3. **Add unit tests** in `backend/tests/test_rules_engine.py` covering boundary values, priority, disabled rules, and invalid values.
4. **Verify**: run `pytest backend/tests/test_rules_engine.py -v`.

## 3. Update the Request Analyzer

1. **Heuristic mode**: edit `backend/app/analyzer/heuristics.py`.
2. **Lexical semantic mode**: edit anchor vocabularies in `backend/app/analyzer/semantic_classifier.py` and keep `TaskType` coverage complete.
3. **Dispatch logic**: edit `backend/app/analyzer/analyzer.py`.
4. **Add tests**: update `backend/tests/test_semantic_classifier.py` or relevant analyzer tests.
5. **Verify**: run `pytest backend/tests/test_semantic_classifier.py -v`.

## 4. Update Default Model Profiles

1. **Edit seed profiles** in `backend/app/storage/database.py`.
2. **Remember existing DBs**: seeding only runs when the `models` table is empty. Existing local `model_router.db` files will not auto-update.
3. **Update tests** if any test relies on specific seeded model IDs (prefer mock models like `mock-fast`, `mock-balanced`, `mock-power` in unit tests).
4. **Verify**: run `pytest -v` and `cd frontend && npm run build`.

## 5. Run Full Local Verification Before Opening a PR

```bash
# Backend test suite
pytest -v

# Frontend TypeScript check & production build
cd frontend
npm ci
npm run build
```
