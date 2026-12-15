"""A scripted model. It gives correct answers about tests/service unless told otherwise."""
import copy
import re

ITEM = {
    "summary": "Get one item", "description": "Returns one item. The id is checked before the size.",
    "params": [
        {"name": "id", "type": "integer", "required": True, "default": None, "enum": [], "minimum": 1, "maximum": None, "description": "Item id.", "evidence": "if err != nil || id < 1 {"},
        {"name": "size", "type": "integer", "required": False, "default": "1", "enum": [], "minimum": 1, "maximum": 5, "description": "Size.", "evidence": "const maxSize = 5"}],
    "responses": [
        {"status": 200, "error_code": None, "when": "The item exists", "evidence": "reply(w, http.StatusOK, Item{ID: id, Color: string(Red), Size: size, URL: \"/items/7\"})"},
        {"status": 400, "error_code": "bad_id", "when": "The id is not a positive integer", "evidence": 'fail(w, http.StatusBadRequest, "bad_id")'},
        {"status": 400, "error_code": "bad_size", "when": "The size is out of range", "evidence": 'fail(w, http.StatusBadRequest, "bad_size")'},
        {"status": 404, "error_code": "no_item", "when": "The item does not exist", "evidence": 'fail(w, http.StatusNotFound, "no_item")'}]}
LIST = {"summary": "List items", "description": "Returns every item.", "params": [],
        "responses": [{"status": 200, "error_code": None, "when": "Always", "evidence": 'reply(w, http.StatusOK, []Item{{ID: 7, Color: string(Red), Size: 1, URL: "/items/7"}})'}]}


class FakeLLM:
    def __init__(self):
        self.calls = []
        self.roles = set()
        self.doubt = False   # the quick check doubts everything, so the full check runs
        self.override = {}   # call name -> list of answers or exceptions, used first

    def check_model(self, role):
        pass

    def ask(self, system, user, schema, name, role="writer", limit=0):
        self.calls.append(name)
        self.roles.add((name, role))
        usage = {"duration": 0.01, "tokens_in": 100, "tokens_out": 10, "tokens_reasoning": 0, "cost": 0.0, "reference_cost": 0.001, "served_by": "fake", "finish": "stop"}
        queue = self.override.get(name)
        if queue:
            a = queue.pop(0)
            if isinstance(a, BaseException):
                a.usage = usage
                raise a
            return (a(user, schema) if callable(a) else copy.deepcopy(a)), usage
        return self.correct(name, user, schema), usage

    def correct(self, name, user, schema):
        if name == "analyst":
            return copy.deepcopy(ITEM if "Route: GET /items/{id}" in user else LIST)
        if name == "summary":
            return {"points": ["- Something changed.", "`NotInTheChange` is new."]}
        if name.startswith("first-judge-"):
            n = schema["properties"]["verdicts"]["minItems"]
            line = next(l for l in user.split("\n") if re.match(r"\d+: .*(func |run:)", l))
            return {"verdicts": [{"id": i, "line": int(line.split(":")[0]), "reason": "", "verdict": "unsupported" if self.doubt else "supported"} for i in range(1, n + 1)]}
        if name.startswith("judge-"):
            n = schema["properties"]["verdicts"]["minItems"]
            quote = next(l for l in user.split("\n") if "func " in l or l.startswith("run:"))
            return {"verdicts": [{"id": i, "quote": quote, "reason": "", "verdict": "supported"} for i in range(1, n + 1)]}
        must = re.search(r"It must mention each of these, spelled like this: (.*)", user)
        block = lambda cites, text: {"heading": "", "style": "bullet", "text": text, "cites": [cites[0]]}
        if "replace" in schema["properties"]:
            cites = schema["properties"]["add"]["items"]["properties"]["cites"]["items"]["enum"]
            return {"replace": [], "delete": [], "add": [block(cites, "Also see " + must[1])] if must else []}
        cites = schema["properties"]["blocks"]["items"]["properties"]["cites"]["items"]["enum"]
        texts = ["This is a fact.", "This is another fact.", "Covers " + (must[1] if must else "the code") + "."]
        return {"blocks": [block(cites, t) for t in texts]}
