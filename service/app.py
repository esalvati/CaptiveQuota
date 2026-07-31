from flask import Flask, request, jsonify, g
import sqlite3
import time
import os
import logging
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST

DB_PATH = os.environ.get('DB_PATH', '/data/data.db')
LIMITE_TEMPO = 2 * 60 * 60 # 2 horas em segundos


def create_acessos_table(db, table_name):
    if table_name not in ('acessos', 'acessos_new'):
        raise ValueError('Invalid table name for acessos schema creation.')

    db.execute(
        f'''
        CREATE TABLE {table_name} (
            cliente_src TEXT NOT NULL,
            primeiro_acesso INTEGER,
            ultimo_acesso INTEGER,
            fgt_hostname TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (cliente_src, fgt_hostname)
        )
        '''
    )


def ensure_schema(db):
    cur = db.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='acessos'")
    if cur.fetchone() is None:
        create_acessos_table(db, 'acessos')
        db.commit()
        return

    cur.execute('PRAGMA table_info(acessos)')
    table_info = cur.fetchall()
    pk_columns = [row[1] for row in sorted((r for r in table_info if r[5] > 0), key=lambda r: r[5])]
    has_composite_pk = pk_columns == ['cliente_src', 'fgt_hostname']

    if has_composite_pk:
        return

    # Rebuild table to switch from single-column PK to composite PK.
    db.execute('DROP TABLE IF EXISTS acessos_new')
    create_acessos_table(db, 'acessos_new')
    db.execute(
        '''
        INSERT INTO acessos_new (cliente_src, primeiro_acesso, ultimo_acesso, fgt_hostname)
        SELECT cliente_src, primeiro_acesso, ultimo_acesso, COALESCE(fgt_hostname, '')
        FROM acessos
        WHERE cliente_src IS NOT NULL AND TRIM(cliente_src) <> ''
        '''
    )
    db.execute('DROP TABLE acessos')
    db.execute('ALTER TABLE acessos_new RENAME TO acessos')
    db.commit()


def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        db = g._database = sqlite3.connect(DB_PATH, check_same_thread=False)
        ensure_schema(db)
        # cursor = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ips'")
        # if cursor.fetchone() is not None:
        #     db.execute('DROP TABLE ips')
    return db

app = Flask(__name__)

REQUEST_COUNT = Counter(
    'captivequota_http_requests_total',
    'Total HTTP requests processed by CaptiveQuota.',
    ['method', 'path', 'status']
)
REQUEST_LATENCY = Histogram(
    'captivequota_http_request_duration_seconds',
    'HTTP request latency in seconds for CaptiveQuota.',
    ['method', 'path']
)

LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
app.logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

# Reuse Gunicorn handlers when running behind Gunicorn so logs are emitted uniformly.
if __name__ != '__main__':
    gunicorn_logger = logging.getLogger('gunicorn.error')
    if gunicorn_logger.handlers:
        app.logger.handlers = gunicorn_logger.handlers
    app.logger.setLevel(gunicorn_logger.level or getattr(logging, LOG_LEVEL, logging.INFO))


@app.before_request
def start_timer():
    g.request_start = time.time()

@app.teardown_appcontext
def close_db(exc):
    db = getattr(g, '_database', None)
    if db:
        db.close()

@app.after_request
def add_cors_headers(response):
    duration = time.time() - getattr(g, 'request_start', time.time())
    duration_ms = int(duration * 1000)
    REQUEST_COUNT.labels(request.method, request.path, str(response.status_code)).inc()
    REQUEST_LATENCY.labels(request.method, request.path).observe(duration)
    app.logger.info(
        '%s %s %s %s %sms ip=%s ua="%s"',
        request.method,
        request.path,
        response.status_code,
        request.query_string.decode('utf-8', errors='replace') if request.query_string else '-',
        duration_ms,
        request.headers.get('X-Forwarded-For', request.remote_addr),
        request.headers.get('User-Agent', '-')
    )

    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response

def novo_dia(ts1, ts2):
    # Testa se é um novo dia
    import datetime
    return datetime.datetime.fromtimestamp(ts1).date() != datetime.datetime.fromtimestamp(ts2).date()


def get_cliente_src():
    return request.args.get('cliente_src') or request.remote_addr


def get_fgt_hostname():
    return request.args.get('fgt_hostname') or ''


@app.route('/status', methods=['GET'])
def status():
    cliente_src = get_cliente_src()
    fgt_hostname = get_fgt_hostname()
    db = get_db()
    cur = db.cursor()
    cur.execute('SELECT primeiro_acesso FROM acessos WHERE cliente_src=? AND fgt_hostname=?', (cliente_src, fgt_hostname))
    row = cur.fetchone()
    agora = int(time.time())
    if row is None:
        cur.execute(
            'INSERT INTO acessos(cliente_src, primeiro_acesso, ultimo_acesso, fgt_hostname) VALUES (?,?,?,?)',
            (cliente_src, agora, agora, fgt_hostname)
        )
        permitido = True
        motivo = 'nunca_acessou'
        primeiro_acesso = None
        decorrido = 0
    else:
        primeiro_acesso = row[0]

        if novo_dia(primeiro_acesso, agora):
            cur.execute(
                'UPDATE acessos SET primeiro_acesso=?, ultimo_acesso=? WHERE cliente_src=? AND fgt_hostname=?',
                (agora, agora, cliente_src, fgt_hostname)
            )
            permitido = True
            motivo = 'novo_dia'
            decorrido = 0
        else:
            cur.execute('UPDATE acessos SET ultimo_acesso=? WHERE cliente_src=? AND fgt_hostname=?', (agora, cliente_src, fgt_hostname))
            decorrido = agora - primeiro_acesso
            permitido = decorrido <= LIMITE_TEMPO
            motivo = 'dentro_limite' if permitido else 'fora_limite'
    db.commit()
    app.logger.info(
        'status_result cliente_src=%s fgt_hostname=%s permitido=%s motivo=%s decorrido=%s',
        cliente_src,
        fgt_hostname,
        permitido,
        motivo,
        decorrido
    )
    return jsonify({
        'permitido': permitido,
        'motivo': motivo,
        'primeiro_acesso': primeiro_acesso,
        'decorrido': decorrido,
        'tempo_limite': LIMITE_TEMPO,
        'cliente_src': cliente_src,
        'fgt_hostname': fgt_hostname,
    }), 200


@app.route('/health', methods=['GET'])
def health():
    return 'ok', 200


@app.route('/metrics', methods=['GET'])
def metrics():
    return generate_latest(), 200, {'Content-Type': CONTENT_TYPE_LATEST}


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 8000)))
