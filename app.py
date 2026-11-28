import os, math, time
from datetime import datetime
from flask import Flask, request, jsonify
from flask_socketio import SocketIO
from flask_sqlalchemy import SQLAlchemy
from flask_cors import CORS
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///bus.db"

# On Render you can set these as Environment Variables.
# If they are not set, the defaults below are used.
DEVICE_API_KEY = os.environ.get("DEVICE_API_KEY", "change-this-secret")

db = SQLAlchemy(app)
app.config["JWT_SECRET_KEY"] = os.environ.get(
    "JWT_SECRET_KEY",
    "campus-bus-demo-secret-key-at-least-32-characters-long")
jwt = JWTManager(app)
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

class Bus(db.Model):
    id = db.Column(db.String(20), primary_key=True)
    name = db.Column(db.String(50))
    route_id = db.Column(db.Integer)

class Stop(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80))
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    route_id = db.Column(db.Integer)
    seq = db.Column(db.Integer)

class Location(db.Model):
    bus_id = db.Column(db.String(20), primary_key=True)
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    speed = db.Column(db.Float, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)

class LocationHistory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bus_id = db.Column(db.String(20), index=True)
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    speed = db.Column(db.Float)
    ts = db.Column(db.DateTime, default=datetime.utcnow)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80))
    email = db.Column(db.String(120), unique=True)
    password_hash = db.Column(db.String(256))
    role = db.Column(db.String(20), default="student")   # student / driver / admin

def is_admin():
    return get_jwt().get("role") == "admin"

# ---------------- Login ----------------
@app.route("/api/register", methods=["POST"])
def register():
    d = request.get_json(force=True)
    name, email, pw = d.get("name"), (d.get("email") or "").lower(), d.get("password")
    if not name or not email or not pw:
        return jsonify(error="name, email and password are required"), 400
    if User.query.filter_by(email=email).first():
        return jsonify(error="email already registered"), 409
    db.session.add(User(name=name, email=email,
                        password_hash=generate_password_hash(pw), role="student"))
    db.session.commit()
    return jsonify(ok=True), 201

@app.route("/api/login", methods=["POST"])
def login():
    d = request.get_json(force=True)
    user = User.query.filter_by(email=(d.get("email") or "").lower()).first()
    if not user or not check_password_hash(user.password_hash, d.get("password") or ""):
        return jsonify(error="wrong email or password"), 401
    token = create_access_token(identity=str(user.id),
                                additional_claims={"role": user.role})
    return jsonify(token=token, role=user.role, name=user.name)

@app.route("/api/me")
@jwt_required()
def me():
    return jsonify(userId=get_jwt()["sub"], role=get_jwt()["role"])

def seed_users():
    if User.query.first():
        return
    for name, email, pw, role in [
        ("Admin", "admin@campus.com", "admin123", "admin"),
        ("Driver One", "driver@campus.com", "driver123", "driver"),
        ("Student One", "student@campus.com", "student123", "student"),
    ]:
        db.session.add(User(name=name, email=email,
                            password_hash=generate_password_hash(pw), role=role))
    db.session.commit()

# ---------------- Helpers ----------------
def haversine_km(lat1, lng1, lat2, lng2):
    R = 6371
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

def eta_minutes(distance_km, speed_kmh):
    speed = speed_kmh if speed_kmh and speed_kmh > 5 else 20
    return round(distance_km / speed * 60, 1)

def save_location(bus_id, lat, lng, speed):
    loc = db.session.get(Location, bus_id) or Location(bus_id=bus_id)
    loc.lat, loc.lng, loc.speed, loc.updated_at = lat, lng, speed, datetime.utcnow()
    db.session.add(loc)
    db.session.add(LocationHistory(bus_id=bus_id, lat=lat, lng=lng, speed=speed))
    db.session.commit()
    socketio.emit("bus_update", {"busId": bus_id, "lat": lat, "lng": lng,
                                 "speed": speed, "ts": int(time.time())})

# ---------------- IoT device endpoints (ESP32 / SIM808) ----------------
# Supports both the existing /api/location format and the /api/gps format.
# Accepted JSON fields:
#   Existing: {"busId":"BUS01", "lat":17.385, "lng":78.4867, "speed":0}
#   Alternate: {"deviceId":"BUS01", "latitude":17.385, "longitude":78.4867, "speed":0}
@app.route("/api/location", methods=["POST"])
@app.route("/api/gps", methods=["POST"])
def receive_location():
    # Keep device authentication enabled for both URLs.
    if request.headers.get("X-API-Key") != DEVICE_API_KEY:
        return jsonify(error="unauthorized"), 401

    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify(error="request body must be valid JSON"), 400

    bus_id = d.get("busId") or d.get("deviceId")
    lat = d.get("lat", d.get("latitude"))
    lng = d.get("lng", d.get("longitude"))
    speed = d.get("speed", 0)

    if not isinstance(bus_id, str) or not bus_id.strip():
        return jsonify(error="busId or deviceId is required"), 400
    bus_id = bus_id.strip().upper()

    try:
        lat = float(lat)
        lng = float(lng)
        speed = float(speed or 0)
    except (TypeError, ValueError):
        return jsonify(error="lat/latitude, lng/longitude and speed must be numbers"), 400

    if not (math.isfinite(lat) and math.isfinite(lng) and math.isfinite(speed)):
        return jsonify(error="GPS values must be finite numbers"), 400
    if not (-90 <= lat <= 90) or not (-180 <= lng <= 180) or speed < 0:
        return jsonify(error="GPS coordinates or speed are out of range"), 400
    if len(bus_id) > 20:
        return jsonify(error="device ID must be 20 characters or fewer"), 400

    save_location(bus_id, lat, lng, speed)
    return jsonify(ok=True, busId=bus_id, lat=lat, lng=lng, speed=speed)

# ---------------- Driver endpoint (phone GPS) ----------------
@app.route("/api/driver/location", methods=["POST"])
@jwt_required()
def driver_location():
    if get_jwt().get("role") != "driver":
        return jsonify(error="drivers only"), 403
    d = request.get_json(force=True)
    lat, lng = d.get("lat"), d.get("lng")
    speed = d.get("speed", 0) or 0
    if lat is None or lng is None:
        return jsonify(error="bad payload"), 400
    bus_id = "PHONE01"
    if not db.session.get(Bus, bus_id):
        db.session.add(Bus(id=bus_id, name="Driver Phone Bus", route_id=1))
        db.session.commit()
    save_location(bus_id, lat, lng, speed)
    return jsonify(ok=True)

# ---------------- Admin endpoints ----------------
@app.route("/api/admin/overview")
@jwt_required()
def admin_overview():
    if not is_admin():
        return jsonify(error="admins only"), 403
    buses_out = []
    for b in Bus.query.all():
        l = db.session.get(Location, b.id)
        buses_out.append({"busId": b.id, "name": b.name, "routeId": b.route_id,
                          "lastSeen": l.updated_at.isoformat() if l else None})
    users_out = [{"id": u.id, "name": u.name, "email": u.email, "role": u.role}
                 for u in User.query.all()]
    stops_out = [{"id": s.id, "name": s.name, "lat": s.lat, "lng": s.lng,
                  "routeId": s.route_id, "seq": s.seq}
                 for s in Stop.query.order_by(Stop.route_id, Stop.seq)]
    return jsonify(buses=buses_out, users=users_out, stops=stops_out)

@app.route("/api/admin/stops", methods=["POST"])
@jwt_required()
def admin_add_stop():
    if not is_admin():
        return jsonify(error="admins only"), 403
    d = request.get_json(force=True)
    name, lat, lng = d.get("name"), d.get("lat"), d.get("lng")
    route_id = d.get("routeId", 1)
    if not name or lat is None or lng is None:
        return jsonify(error="name, lat and lng are required"), 400
    last = Stop.query.filter_by(route_id=route_id).order_by(Stop.seq.desc()).first()
    seq = (last.seq + 1) if last and last.seq else 1
    s = Stop(name=name, lat=float(lat), lng=float(lng), route_id=route_id, seq=seq)
    db.session.add(s)
    db.session.commit()
    return jsonify(id=s.id, seq=s.seq), 201

@app.route("/api/admin/stops/<int:stop_id>", methods=["DELETE"])
@jwt_required()
def admin_delete_stop(stop_id):
    if not is_admin():
        return jsonify(error="admins only"), 403
    s = db.session.get(Stop, stop_id)
    if not s:
        return jsonify(error="not found"), 404
    db.session.delete(s)
    db.session.commit()
    return jsonify(ok=True)

@app.route("/api/admin/buses", methods=["POST"])
@jwt_required()
def admin_add_bus():
    if not is_admin():
        return jsonify(error="admins only"), 403
    d = request.get_json(force=True)
    bus_id, name = (d.get("busId") or "").strip().upper(), d.get("name")
    if not bus_id or not name:
        return jsonify(error="busId and name are required"), 400
    if db.session.get(Bus, bus_id):
        return jsonify(error="bus id already exists"), 409
    db.session.add(Bus(id=bus_id, name=name, route_id=d.get("routeId", 1)))
    db.session.commit()
    return jsonify(ok=True), 201

@app.route("/api/admin/buses/<bus_id>", methods=["DELETE"])
@jwt_required()
def admin_delete_bus(bus_id):
    if not is_admin():
        return jsonify(error="admins only"), 403
    b = db.session.get(Bus, bus_id)
    if not b:
        return jsonify(error="not found"), 404
    loc = db.session.get(Location, bus_id)
    if loc:
        db.session.delete(loc)
    db.session.delete(b)
    db.session.commit()
    return jsonify(ok=True)

@app.route("/api/admin/users", methods=["POST"])
@jwt_required()
def admin_add_user():
    if not is_admin():
        return jsonify(error="admins only"), 403
    d = request.get_json(force=True)
    name, email, pw = d.get("name"), (d.get("email") or "").lower(), d.get("password")
    role = d.get("role", "driver")
    if role not in ("student", "driver", "admin"):
        return jsonify(error="role must be student, driver or admin"), 400
    if not name or not email or not pw:
        return jsonify(error="name, email and password are required"), 400
    if User.query.filter_by(email=email).first():
        return jsonify(error="email already registered"), 409
    db.session.add(User(name=name, email=email,
                        password_hash=generate_password_hash(pw), role=role))
    db.session.commit()
    return jsonify(ok=True), 201

# ---------------- App endpoints ----------------
@app.route("/api/buses")
def buses():
    out = []
    for b in Bus.query.all():
        l = db.session.get(Location, b.id)
        out.append({"busId": b.id, "name": b.name, "routeId": b.route_id,
                    "lat": l.lat if l else None, "lng": l.lng if l else None,
                    "speed": l.speed if l else 0,
                    "lastSeen": l.updated_at.isoformat() if l else None})
    return jsonify(out)

@app.route("/api/stops")
def stops():
    q = Stop.query
    if request.args.get("routeId"):
        q = q.filter_by(route_id=int(request.args["routeId"]))
    return jsonify([{"id": s.id, "name": s.name, "lat": s.lat,
                     "lng": s.lng, "seq": s.seq} for s in q.order_by(Stop.seq)])

@app.route("/api/eta")
def eta():
    bus_id, stop_id = request.args["busId"], int(request.args["stopId"])
    l, s = db.session.get(Location, bus_id), db.session.get(Stop, stop_id)
    if not l or not s:
        return jsonify(error="not found"), 404
    dist = haversine_km(l.lat, l.lng, s.lat, s.lng)
    return jsonify(distanceKm=round(dist, 2), etaMin=eta_minutes(dist, l.speed))

@app.route("/api/check")
def check():

    locations = Location.query.all()

    result = []

    for loc in locations:
        result.append({
            "busId": loc.bus_id,
            "lat": loc.lat,
            "lng": loc.lng,
            "speed": loc.speed,
            "updated_at": loc.updated_at.isoformat()
        })

    return jsonify(result)

@app.route("/api/health")
def health():
    return jsonify(status="ok")

# ---------------- "Bus approaching" alerts ----------------
notified = set()

def approach_checker():
    while True:
        socketio.sleep(5)
        with app.app_context():
            for loc in Location.query.all():
                bus = db.session.get(Bus, loc.bus_id)
                if not bus:
                    continue
                for s in Stop.query.filter_by(route_id=bus.route_id):
                    d = haversine_km(loc.lat, loc.lng, s.lat, s.lng)
                    key = (loc.bus_id, s.id)
                    if d < 0.5 and key not in notified:
                        notified.add(key)
                        socketio.emit("bus_approaching", {
                            "busId": loc.bus_id, "stopId": s.id,
                            "stopName": s.name, "distanceKm": round(d, 2)})
                    elif d > 1.0:
                        notified.discard(key)

# ---------------- Sample data ----------------
def seed():
    if Bus.query.first():
        return
    db.session.add(Bus(id="BUS01", name="Campus Bus 1", route_id=1))
    sample = [("Main Gate", 17.3850, 78.4867), ("Library", 17.3880, 78.4900),
              ("Hostel Block", 17.3910, 78.4940), ("Sports Complex", 17.3940, 78.4980)]
    for i, (n, la, lo) in enumerate(sample, 1):
        db.session.add(Stop(name=n, lat=la, lng=lo, route_id=1, seq=i))
    db.session.commit()

# ---------------- Startup (runs on your laptop AND on Render/gunicorn) ----------------
with app.app_context():
    db.create_all()
    seed()
    seed_users()

_background_started = False

def start_background():
    global _background_started
    if not _background_started:
        _background_started = True
        socketio.start_background_task(approach_checker)

start_background()

# ---------------- Local run only ----------------
if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)
