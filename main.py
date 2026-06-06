"""
FastAPI server — auto-starts Telegram bot on launch.
Includes full API endpoints for dashboard
"""
import asyncio, logging, os, json
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
import uvicorn
import database
from telegram_bot.bot import run_polling

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)
_tasks: list[asyncio.Task] = []

# Define paths
BASE_DIR = Path(__file__).parent
SESSIONS_DIR = BASE_DIR / "data" / "sessions"
TEMPLATES_DIR = BASE_DIR / "templates"

# Create directories if they don't exist
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

def get_session_path(telegram_id: int) -> Path:
    """Get session file path for a user"""
    user_session_dir = SESSIONS_DIR / str(telegram_id)
    user_session_dir.mkdir(parents=True, exist_ok=True)
    return user_session_dir / "session.session"

def cleanup_temp_session(telegram_id: int):
    """Clean up temporary session directory"""
    temp_dir = SESSIONS_DIR / "temp" / str(telegram_id)
    if temp_dir.exists():
        import shutil
        shutil.rmtree(temp_dir)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 FastAPI starting...")
    await database.init_db()
    logger.info("✅ Database ready")
    
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if tg_token and tg_token != "your_telegram_bot_token_here":
        t = asyncio.create_task(run_polling(tg_token), name="telegram-bot")
        _tasks.append(t)
        logger.info("✅ Telegram bot started")
    else:
        logger.warning("⚠️ TELEGRAM_BOT_TOKEN not set")
    
    yield
    
    for task in _tasks:
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    logger.info("✅ Shutdown complete")

app = FastAPI(title="MyBot API", version="1.0.0", lifespan=lifespan)

# ========== Basic Endpoints ==========

@app.get("/")
async def root():
    return {"status": "online", "service": "MyBot API v1.0.0"}

@app.get("/health")
async def health():
    stats = await database.get_stats()
    running = [t.get_name() for t in _tasks if not t.done()]
    return {"status": "healthy", "bots_running": running, "stats": stats}

# ========== Dashboard HTML ==========

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """Serve the dashboard HTML"""
    html_path = TEMPLATES_DIR / "index.html"
    
    # Create default HTML if not exists
    if not html_path.exists():
        default_html = """<!DOCTYPE html>
<html>
<head>
    <title>Telegram Bot Dashboard</title>
    <meta charset="UTF-8">
    <style>
        body { font-family: Arial, sans-serif; margin: 20px; background: #f5f5f5; }
        .container { max-width: 1200px; margin: 0 auto; }
        .header { background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 20px; border-radius: 10px; margin-bottom: 20px; }
        .stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin-bottom: 20px; }
        .stat-card { background: white; padding: 20px; border-radius: 10px; text-align: center; box-shadow: 0 2px 5px rgba(0,0,0,0.1); }
        .stat-number { font-size: 32px; font-weight: bold; color: #667eea; }
        .stat-label { color: #666; margin-top: 5px; }
        table { width: 100%; background: white; border-collapse: collapse; border-radius: 10px; overflow: hidden; box-shadow: 0 2px 5px rgba(0,0,0,0.1); }
        th, td { padding: 12px; text-align: left; border-bottom: 1px solid #ddd; }
        th { background: #667eea; color: white; }
        tr:hover { background: #f5f5f5; }
        .badge { display: inline-block; padding: 3px 8px; border-radius: 5px; font-size: 12px; }
        .badge-active { background: #d4edda; color: #155724; }
        .badge-inactive { background: #f8d7da; color: #721c24; }
        .refresh-btn { background: #28a745; color: white; border: none; padding: 10px 20px; border-radius: 5px; cursor: pointer; margin-left: 10px; }
        .tab-btn { background: white; border: none; padding: 10px 20px; margin-right: 5px; cursor: pointer; border-radius: 5px; }
        .tab-btn.active { background: #667eea; color: white; }
        .search-box { margin-bottom: 15px; }
        .search-box input { width: 100%; padding: 10px; border: 1px solid #ddd; border-radius: 5px; }
        .loading { text-align: center; padding: 40px; color: #666; }
        .footer { text-align: center; margin-top: 20px; color: #666; }
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>🤖 Telegram Bot Dashboard</h1>
            <p>Monitor users, sessions, messages, and system statistics</p>
            <button class="refresh-btn" onclick="location.reload()">🔄 Refresh</button>
        </div>
        
        <div class="stats-grid" id="statsGrid">
            <div class="stat-card"><div class="stat-number" id="totalUsers">-</div><div class="stat-label">Total Users</div></div>
            <div class="stat-card"><div class="stat-number" id="activeSessions">-</div><div class="stat-label">Active Sessions</div></div>
            <div class="stat-card"><div class="stat-number" id="totalMessages">-</div><div class="stat-label">Total Messages</div></div>
            <div class="stat-card"><div class="stat-number" id="activeToday">-</div><div class="stat-label">Active Today</div></div>
        </div>
        
        <div>
            <button class="tab-btn active" onclick="showTab('users')">👥 Users</button>
            <button class="tab-btn" onclick="showTab('sessions')">🔐 Sessions</button>
            <button class="tab-btn" onclick="showTab('messages')">💬 Messages</button>
        </div>
        
        <div id="usersTab" class="table-container" style="margin-top:20px">
            <div class="search-box"><input type="text" id="userSearch" placeholder="Search users..." onkeyup="filterTable('usersTable', this.value)"></div>
            <table id="usersTable"><thead><tr><th>ID</th><th>Name</th><th>Username</th><th>Telegram ID</th><th>Messages</th><th>Joined</th></tr></thead><tbody id="usersBody"><tr><td colspan="6" class="loading">Loading...</td></tr></tbody></table>
        </div>
        
        <div id="sessionsTab" class="table-container" style="margin-top:20px;display:none">
            <div class="search-box"><input type="text" id="sessionSearch" placeholder="Search sessions..." onkeyup="filterTable('sessionsTable', this.value)"></div>
            <table id="sessionsTable"><thead><tr><th>Telegram ID</th><th>Phone Number</th><th>Created At</th><th>Status</th><th>Action</th></tr></thead><tbody id="sessionsBody"><tr><td colspan="5" class="loading">Loading...</td></tr></tbody></table>
        </div>
        
        <div id="messagesTab" class="table-container" style="margin-top:20px;display:none">
            <div class="search-box"><input type="text" id="msgSearch" placeholder="Search messages..." onkeyup="filterTable('messagesTable', this.value)"></div>
            <table id="messagesTable"><thead><tr><th>Time</th><th>User</th><th>Content</th><th>Direction</th></tr></thead><tbody id="messagesBody"><tr><td colspan="4" class="loading">Loading...</td></tr></tbody></table>
        </div>
        
        <div class="footer"><p>Telegram Bot Dashboard | Auto-refreshes every 30 seconds</p></div>
    </div>
    
    <script>
        async function loadData() {
            await Promise.all([loadUsers(), loadSessions(), loadMessages(), loadStats()]);
        }
        
        async function loadUsers() {
            try {
                const resp = await fetch('/api/users');
                const data = await resp.json();
                const users = data.users || [];
                document.getElementById('totalUsers').innerText = users.length;
                const tbody = document.getElementById('usersBody');
                if (users.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="6">No users found</td></tr>';
                    return;
                }
                tbody.innerHTML = users.map(u => `<tr>
                    <td><code>${(u.id || '').substring(0,8)}...</code></td>
                    <td><b>${escapeHtml(u.telegram_name || '-')}</b></td>
                    <td>${u.telegram_username ? '@' + escapeHtml(u.telegram_username) : '-'}</td>
                    <td><code>${u.telegram_id}</code></td>
                    <td>${u.message_count || 0}</td>
                    <td>${u.joined_at || '-'}</td>
                </tr>`).join('');
            } catch(e) { console.error('Users error:', e); }
        }
        
        async function loadSessions() {
            try {
                const resp = await fetch('/api/sessions');
                const data = await resp.json();
                const sessions = data.sessions || [];
                document.getElementById('activeSessions').innerText = sessions.length;
                const tbody = document.getElementById('sessionsBody');
                if (sessions.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="5">No active sessions</td></tr>';
                    return;
                }
                tbody.innerHTML = sessions.map(s => `<tr>
                    <td><code>${s.telegram_id}</code></td>
                    <td><code>${s.phone_number || '-'}</code></td>
                    <td>${s.created_at || '-'}</td>
                    <td><span class="badge badge-active">Active</span></td>
                    <td><button onclick="revoke('${s.telegram_id}')" style="background:#dc3545;color:white;border:none;padding:5px 10px;border-radius:5px;cursor:pointer;">Revoke</button></td>
                </tr>`).join('');
            } catch(e) { console.error('Sessions error:', e); }
        }
        
        async function loadMessages() {
            try {
                const resp = await fetch('/api/messages?limit=50');
                const data = await resp.json();
                const messages = data.messages || [];
                document.getElementById('totalMessages').innerText = messages.length;
                const tbody = document.getElementById('messagesBody');
                if (messages.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="4">No messages found</td></tr>';
                    return;
                }
                tbody.innerHTML = messages.map(m => `<tr>
                    <td>${m.created_at || '-'}</td>
                    <td><b>${escapeHtml(m.telegram_name || m.user_id || '-')}</b></td>
                    <td style="max-width:300px;overflow-x:auto">${escapeHtml((m.content || '').substring(0,100))}${(m.content || '').length > 100 ? '...' : ''}</td>
                    <td><span class="badge badge-${m.direction === 'in' ? 'inactive' : 'active'}">${m.direction || '-'}</span></td>
                </tr>`).join('');
            } catch(e) { console.error('Messages error:', e); }
        }
        
        async function loadStats() {
            try {
                const resp = await fetch('/api/stats');
                const data = await resp.json();
                document.getElementById('activeToday').innerText = data.active_today || 0;
            } catch(e) { console.error('Stats error:', e); }
        }
        
        async function revoke(telegramId) {
            if (confirm(`Revoke session for user ${telegramId}?`)) {
                try {
                    const resp = await fetch(`/api/sessions/revoke/${telegramId}`, { method: 'POST' });
                    if (resp.ok) {
                        alert('Session revoked!');
                        loadSessions();
                    } else {
                        alert('Failed to revoke');
                    }
                } catch(e) { alert('Error: ' + e); }
            }
        }
        
        function showTab(tab) {
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
            event.target.classList.add('active');
            document.getElementById('usersTab').style.display = tab === 'users' ? 'block' : 'none';
            document.getElementById('sessionsTab').style.display = tab === 'sessions' ? 'block' : 'none';
            document.getElementById('messagesTab').style.display = tab === 'messages' ? 'block' : 'none';
        }
        
        function filterTable(tableId, text) {
            const table = document.getElementById(tableId);
            const rows = table.querySelectorAll('tbody tr');
            const lower = text.toLowerCase();
            rows.forEach(row => {
                row.style.display = row.innerText.toLowerCase().includes(lower) ? '' : 'none';
            });
        }
        
        function escapeHtml(text) {
            if (!text) return '';
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }
        
        loadData();
        setInterval(loadData, 30000);
    </script>
</body>
</html>"""
        html_path.write_text(default_html, encoding='utf-8')
    
    return HTMLResponse(content=html_path.read_text(encoding='utf-8'))

# ========== API Endpoints ==========

@app.get("/api/stats")
async def get_stats():
    """Get system statistics"""
    try:
        stats = await database.get_stats()
        return JSONResponse(content=stats)
    except Exception as e:
        logger.error(f"Stats error: {e}")
        return JSONResponse(content={"total_users": 0, "total_messages": 0, "active_today": 0, "total_broadcasts": 0, "active_sessions": 0})

@app.get("/api/users")
async def get_users():
    """Get all users"""
    try:
        users = await database.get_all_users()
        return JSONResponse(content={"count": len(users), "users": users})
    except Exception as e:
        logger.error(f"Users error: {e}")
        return JSONResponse(content={"count": 0, "users": []})

@app.get("/api/messages")
async def get_messages(limit: int = 50):
    """Get recent messages"""
    try:
        if limit > 200:
            limit = 200
        msgs = await database.get_recent_messages(limit)
        return JSONResponse(content={"count": len(msgs), "messages": msgs})
    except Exception as e:
        logger.error(f"Messages error: {e}")
        return JSONResponse(content={"count": 0, "messages": []})

@app.get("/api/sessions")
async def get_sessions():
    """Get all active sessions"""
    try:
        async with aiosqlite.connect(database.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("""
                SELECT telegram_id, phone_number, created_at, last_used 
                FROM user_sessions WHERE is_active = 1
                ORDER BY created_at DESC
            """) as cur:
                sessions = [dict(r) for r in await cur.fetchall()]
        return JSONResponse(content={"count": len(sessions), "sessions": sessions})
    except Exception as e:
        logger.error(f"Sessions error: {e}")
        return JSONResponse(content={"count": 0, "sessions": []})

@app.post("/api/sessions/revoke/{telegram_id}")
async def revoke_session(telegram_id: str):
    """Revoke a user's session"""
    try:
        await database.revoke_user_session(telegram_id)
        
        # Delete session file
        session_path = get_session_path(int(telegram_id))
        if session_path.exists():
            session_path.unlink()
        
        cleanup_temp_session(int(telegram_id))
        
        return JSONResponse(content={"status": "revoked", "telegram_id": telegram_id})
    except Exception as e:
        logger.error(f"Revoke error: {e}")
        return JSONResponse(content={"status": "error", "error": str(e)}, status_code=500)

@app.get("/api/session-files")
async def get_session_files():
    """Get session files information"""
    try:
        files_info = []
        if SESSIONS_DIR.exists():
            for item in SESSIONS_DIR.iterdir():
                if item.is_dir() and item.name != "temp":
                    session_file = item / "session.session"
                    if session_file.exists():
                        files_info.append(f"{item.name}/session.session")
                    else:
                        files_info.append(f"{item.name}/ (no file)")
        
        return JSONResponse(content={
            "location": str(SESSIONS_DIR.absolute()),
            "total_files": len(files_info),
            "files": files_info
        })
    except Exception as e:
        return JSONResponse(content={"location": str(SESSIONS_DIR), "total_files": 0, "files": []})

@app.get("/api/sessions/all")
async def get_all_sessions_details():
    """Get all sessions with file info"""
    try:
        async with aiosqlite.connect(database.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("""
                SELECT telegram_id, phone_number, created_at, last_used, is_active 
                FROM user_sessions ORDER BY created_at DESC
            """) as cur:
                sessions = [dict(r) for r in await cur.fetchall()]
        
        for session in sessions:
            telegram_id = session.get('telegram_id')
            if telegram_id:
                session_path = SESSIONS_DIR / str(telegram_id) / "session.session"
                session['file_exists'] = session_path.exists()
        
        return JSONResponse(content={"sessions": sessions})
    except Exception as e:
        return JSONResponse(content={"sessions": []})

# ========== Import aiosqlite for the sessions endpoint ==========
import aiosqlite

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host=host, port=port, reload=False)