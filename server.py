# -*- coding: utf-8 -*-
import sys
import asyncio, json, os, copy, secrets, traceback, random, sqlite3
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
import uvicorn

app = FastAPI(title="LOL Draft")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    BASE_DIR = sys._MEIPASS

TIER_VALUES = {"S": 2000, "A": 1000, "B": 700, "C": 300}
RAW = [
    ("攀", "S"),
    ("枫", "S"),
    ("凡", "S"),
    ("腾", "A"),
    ("朕", "A"),
    ("豪", "A"),
    ("蛋", "A"),
    ("涵", "B"),
    ("震", "B"),
    ("轩", "B"),
    ("骏", "C"),
    ("夫", "C"),
    ("博", "C"),
]
INCOMPATIBLE = [{"腾", "蛋"}, {"朕", "轩"}]

# Data storage: local uses JSON, Railway uses SQLite
ON_RAILWAY = "RAILWAY_ENVIRONMENT" in os.environ or "RAILWAY_SERVICE_NAME" in os.environ
if ON_RAILWAY:
    DATA_DIR = os.environ.get("DATA_DIR", "/data")
    os.makedirs(DATA_DIR, exist_ok=True)
    DB_PATH = os.path.join(DATA_DIR, "draft.db")
else:
    if getattr(sys, "frozen", False):
        DATA_FILE = os.path.join(os.path.dirname(sys.executable), "draft_data.json")
    else:
        DATA_FILE = os.path.join(BASE_DIR, "draft_data.json")


def build_players():
    return [{"name": n, "tier": t, "base_value": TIER_VALUES[t], "value": TIER_VALUES[t], "adjustment": 0, "matches": 0} for n, t in RAW]

# SQLite helpers (used on Railway)
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS players (name TEXT PRIMARY KEY, tier TEXT, base_value INTEGER, value INTEGER, adjustment INTEGER DEFAULT 0, matches INTEGER DEFAULT 0)")
        conn.commit()

def load_players_db():
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM players").fetchall()
    if not rows:
        # First run: seed from build_players
        players = build_players()
        save_players_db(players)
        return players
    return [{"name": r["name"], "tier": r["tier"], "base_value": r["base_value"], "value": r["value"], "adjustment": r["adjustment"], "matches": r["matches"]} for r in rows]

def save_players_db(plist):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM players")
        for p in plist:
            conn.execute("INSERT OR REPLACE INTO players (name,tier,base_value,value,adjustment,matches) VALUES (?,?,?,?,?,?)",
                (p["name"], p["tier"], p["base_value"], p["value"], p.get("adjustment",0), p.get("matches",0)))
        conn.commit()


def load_players():
    if ON_RAILWAY:
        return load_players_db()
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "players" in data:
                for p in data["players"]:
                    if p.get("base_value") != TIER_VALUES.get(p.get("tier"), -1):
                        return build_players()
                return data["players"]
        except:
            pass
    return build_players()


def save_players(plist):
    if ON_RAILWAY:
        save_players_db(plist)
        return
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump({"players": plist, "history": []}, f, ensure_ascii=False, indent=2)


class DraftEngine:
    def __init__(self, players):
        self.all = copy.deepcopy(players)
        self.pool = copy.deepcopy(players)
        self.red_cap = self.blue_cap = None
        self.red_team = []
        self.blue_team = []
        self.red_budget = 0
        self.blue_budget = 0
        self.turn = "red"
        self.done = False
        self.first_pick_team = None

    def set_captains(self, rn, bn):
        self.red_cap_name = rn
        self.blue_cap_name = bn
        half = sum(p["value"] for p in self.all) // 2
        rp = next((p for p in self.all if p["name"] == rn), None)
        bp = next((p for p in self.all if p["name"] == bn), None)
        self.pool = copy.deepcopy(self.all)
        if rp:
            self.red_cap = copy.deepcopy(rp)
            self.red_budget = half - rp["value"]
            self.red_team = [copy.deepcopy(rp)]
            self.pool = [p for p in self.pool if p["name"] != rn]
        else:
            self.red_cap = None
            self.red_budget = half
            self.red_team = []
        if bp:
            self.blue_cap = copy.deepcopy(bp)
            self.blue_budget = half - bp["value"]
            self.blue_team = [copy.deepcopy(bp)]
            self.pool = [p for p in self.pool if p["name"] != bn]
        else:
            self.blue_cap = None
            self.blue_budget = half
            self.blue_team = []

    def tg(self, team):
        return self.red_team if team == "red" else self.blue_team

    def gb(self, team):
        return self.red_budget if team == "red" else self.blue_budget

    def sb(self, team, v):
        if team == "red":
            self.red_budget = v
        else:
            self.blue_budget = v

    def is_full(self, team):
        return len(self.tg(team)) >= 5

    def can_afford_any(self, team):
        if not self.pool:
            return False
        b = self.gb(team)
        return any(p["value"] <= b for p in self.pool)

    def pick(self, team, pname):
        if self.is_full(team):
            return False, "队伍已满"
        p = next((x for x in self.pool if x["name"] == pname), None)
        if not p:
            return False, "不在待选池"
        if self.gb(team) < p["value"]:
            return False, "资金不足(" + str(p["value"]) + ")"
        for pair in INCOMPATIBLE:
            if pname in pair:
                other = next(iter(pair - {pname}))
                if other in {x["name"] for x in self.tg(team)}:
                    return False, pname + "和" + other + "不可同队"
        self.pool.remove(p)
        self.tg(team).append(copy.deepcopy(p))
        self.sb(team, self.gb(team) - p["value"])
        if len(self.red_team) >= 5 and len(self.blue_team) >= 5:
            self.done = True
        self._advance_turn()
        return True, ""

    def _advance_turn(self):
        # Always toggle turn first
        self.turn = "blue" if self.turn == "red" else "red"
        # Then skip if the new turn is stuck (full or can't afford)
        for _ in range(4):
            if self.is_full(self.turn):
                self.turn = "blue" if self.turn == "red" else "red"
                continue
            if not self.can_afford_any(self.turn):
                self.turn = "blue" if self.turn == "red" else "red"
                continue
            break

    def unpick(self, team, pname):
        t = self.tg(team)
        if not t:
            return False, "队伍为空"
        idx = next((i for i, x in enumerate(t) if x["name"] == pname and i > 0), None)
        if idx is None:
            return False, "不可移除队长或不在队中"
        removed = t.pop(idx)
        self.pool.append(removed)
        self.sb(team, self.gb(team) + removed["value"])
        self.done = False
        self.turn = team
        return True, ""


class Room:
    def __init__(self, code, host_name):
        self.code = code
        self.host = host_name
        self.clients = {}
        self.players_db = load_players()
        self.phase = "lobby"
        self.engine = None
        self.red_cap_name = None
        self.blue_cap_name = None
        self.red_cap_ws = None
        self.blue_cap_ws = None
        self.dice_results = {}
        self.dice_winner = None
        self.first_pick_team = None
        self.match_result = None

    def to_dict(self):
        d = {
            "code": self.code, "host": self.host, "phase": self.phase,
            "players_db": self.players_db,
            "red_cap": self.red_cap_name, "blue_cap": self.blue_cap_name,
            "dice_results": self.dice_results, "dice_winner": self.dice_winner,
            "first_pick_team": self.first_pick_team, "match_result": self.match_result,
        }
        if self.engine:
            d["red_team"] = [p["name"] for p in self.engine.red_team]
            d["blue_team"] = [p["name"] for p in self.engine.blue_team]
            d["red_budget"] = self.engine.red_budget
            d["blue_budget"] = self.engine.blue_budget
            d["turn"] = self.engine.turn
            d["done"] = self.engine.done
            d["pool"] = [p["name"] for p in self.engine.pool]
        cl = {}
        for ws, info in self.clients.items():
            cl[id(ws)] = {"name": info["name"], "team": info.get("team")}
        d["client_list"] = list(cl.values())
        return d


rooms = {}


async def broadcast(room, msg):
    dead = []
    for ws in room.clients:
        try:
            await ws.send_json(msg)
        except:
            dead.append(ws)
    for ws in dead:
        if ws in room.clients:
            del room.clients[ws]


@app.websocket("/ws/{code}")
async def ws_endpoint(ws: WebSocket, code: str):
    await ws.accept()
    if code not in rooms:
        await ws.send_json({"type": "error", "msg": "房间不存在"})
        await ws.close()
        return
    room = rooms[code]
    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)
            a = data.get("action", "")
            name = data.get("name", "")
            if a == "join":
                room.clients[ws] = {"name": name, "team": None}
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "join_team" and room.phase == "lobby":
                team = data.get("team")
                if team in ("red", "blue"):
                    room.clients[ws]["team"] = team
                    if team == "red" and room.red_cap_ws is None:
                        room.red_cap_ws = ws
                        room.red_cap_name = name
                    elif team == "blue" and room.blue_cap_ws is None:
                        room.blue_cap_ws = ws
                        room.blue_cap_name = name
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "leave_team" and room.phase == "lobby":
                if room.clients[ws].get("team") == "red":
                    room.red_cap_ws = None
                    room.red_cap_name = None
                elif room.clients[ws].get("team") == "blue":
                    room.blue_cap_ws = None
                    room.blue_cap_name = None
                room.clients[ws]["team"] = None
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "start_team_select" and name == room.host:
                room.phase = "team_select"
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "start_dice" and name == room.host and room.phase in ("lobby", "team_select"):
                if room.red_cap_name and room.blue_cap_name:
                    room.phase = "dice"
                    room.dice_results = {}
                    room.dice_winner = None
                    room.first_pick_team = None
                    await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "roll_dice" and room.phase == "dice":
                if room.dice_winner:
                    await ws.send_json({"type": "error", "msg": "已经摇过了"})
                    continue
                val = random.randint(1, 6)
                room.dice_results[name] = val
                if len(room.dice_results) == 2:
                    red_roll = room.dice_results.get(room.red_cap_name, 0)
                    blue_roll = room.dice_results.get(room.blue_cap_name, 0)
                    if red_roll > blue_roll:
                        room.dice_winner = "red"
                    elif blue_roll > red_roll:
                        room.dice_winner = "blue"
                    else:
                        room.dice_results = {}
                        await broadcast(room, {"type": "state", "state": room.to_dict()})
                        continue
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "set_dice_choice" and room.phase == "dice" and room.dice_winner:
                cap_name = room.red_cap_name if room.dice_winner == "red" else room.blue_cap_name
                if name != cap_name and name != room.host:
                    await ws.send_json({"type": "error", "msg": "只有胜者或房主可以选择"})
                    continue
                choice = data.get("choice")
                room.first_pick_team = choice
                room.phase = "draft"
                room.engine = DraftEngine(room.players_db)
                room.engine.set_captains(room.red_cap_name, room.blue_cap_name)
                if room.first_pick_team:
                    room.engine.turn = room.first_pick_team
                room.engine.first_pick_team = room.first_pick_team
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "pick" and room.phase == "draft" and room.engine:
                turn = room.engine.turn
                cap_ws = room.red_cap_ws if turn == "red" else room.blue_cap_ws
                if ws != cap_ws:
                    await ws.send_json({"type": "error", "msg": "不是你的回合"})
                    continue
                ok, msg = room.engine.pick(turn, data.get("player", ""))
                if ok:
                    await broadcast(room, {"type": "state", "state": room.to_dict()})
                else:
                    await ws.send_json({"type": "error", "msg": msg})

            elif a == "unpick" and room.phase == "draft" and room.engine:
                team = data.get("team")
                cap_ws = room.red_cap_ws if team == "red" else room.blue_cap_ws
                if ws != cap_ws:
                    await ws.send_json({"type": "error", "msg": "不是你的队伍"})
                    continue
                ok, msg = room.engine.unpick(team, data.get("player", ""))
                if ok:
                    await broadcast(room, {"type": "state", "state": room.to_dict()})
                else:
                    await ws.send_json({"type": "error", "msg": msg})

            elif a == "confirm_teams" and name == room.host:
                if room.phase == "draft":
                    room.phase = "teams"
                elif room.phase == "teams":
                    room.phase = "match"
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "save_match" and name == room.host and room.phase == "match":
                winner = data.get("winner")
                bo = data.get("bo", "bo5")
                dm = {"bo5": 1000, "bo3": 600, "bo1": 200}
                td = dm.get(bo, 600)
                pp = td // 5
                wt = room.engine.red_team if winner == "red" else room.engine.blue_team
                lt = room.engine.blue_team if winner == "red" else room.engine.red_team
                for p in wt:
                    pl = next((x for x in room.players_db if x["name"] == p["name"]), None)
                    if pl:
                        pl["value"] += pp
                        pl["adjustment"] = pl.get("adjustment", 0) + pp
                        pl["matches"] = pl.get("matches", 0) + 1
                for p in lt:
                    pl = next((x for x in room.players_db if x["name"] == p["name"]), None)
                    if pl:
                        pl["value"] = max(0, pl["value"] - pp)
                        pl["adjustment"] = pl.get("adjustment", 0) - pp
                        pl["matches"] = pl.get("matches", 0) + 1
                save_players(room.players_db)
                room.match_result = {"winner": winner, "bo": bo, "pp": pp, "td": td}
                room.phase = "result"
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "reset_values" and name == room.host:
                room.players_db = build_players()
                save_players(room.players_db)
                await broadcast(room, {"type": "state", "state": room.to_dict()})

            elif a == "back_lobby" and name == room.host:
                room.phase = "lobby"
                room.engine = None
                room.red_cap_ws = None
                room.blue_cap_ws = None
                room.dice_results = {}
                room.dice_winner = None
                room.first_pick_team = None
                room.match_result = None
                for c in room.clients.values():
                    c["team"] = None
                await broadcast(room, {"type": "state", "state": room.to_dict()})

    except WebSocketDisconnect:
        pass
    except Exception:
        traceback.print_exc()
    finally:
        if ws in room.clients:
            del room.clients[ws]
        if ws is room.red_cap_ws:
            room.red_cap_ws = None
        if ws is room.blue_cap_ws:
            room.blue_cap_ws = None
        if not room.clients:
            rooms.pop(code, None)
        else:
            try:
                await broadcast(room, {"type": "state", "state": room.to_dict()})
            except Exception:
                pass


@app.post("/api/create_room")
async def create_room(data: dict):
    code = secrets.token_hex(3).upper()
    rooms[code] = Room(code, data.get("host_name", "房主"))
    return {"room_code": code}


@app.get("/api/leaderboard")
async def leaderboard():
    players = load_players()
    return {"players": players}


@app.get("/", response_class=HTMLResponse)
async def home():
    p = os.path.join(BASE_DIR, "templates", "index.html")
    with open(p, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 58097))
    host = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"
    print(f"LOL Draft Server: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)
