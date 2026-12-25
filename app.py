import os
import json
import uuid
import random
import string
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, request, jsonify, send_from_directory, Response
from flask_cors import CORS
import boto3
from botocore.exceptions import ClientError

app = Flask(__name__, static_folder='.')
CORS(app)

ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASS = os.environ.get('ADMIN_PASS', 'admin123')
TELEGRAM_CHANNEL = os.environ.get('TELEGRAM_CHANNEL', 'https://t.me/+lyA2-Pk6AOkzMWY1')
ADMIN_INVITE_CODE = os.environ.get('ADMIN_INVITE_CODE', 'NEXUS')
MIN_WITHDRAW = float(os.environ.get('MIN_WITHDRAW', '20.0'))

DATA_FILE = 'studio_data.json'
SESSIONS = {}


def load_data():
    if not os.path.exists(DATA_FILE):
        return {
            'notice': 'Nexus Bedrock: 仅限受邀用户使用。请提交有效的管理员 IAM Access Key (AKIA...) + Secret Key，切勿提交 ABSK 密钥。',
            'default_rate': 17.0,
            'min_withdraw': MIN_WITHDRAW,
            'users': {},
            'accounts': [],
            'withdrawals': []
        }
    with open(DATA_FILE, 'r', encoding='utf-8') as f:
        data = json.load(f)
    data.setdefault('default_rate', 17.0)
    data.setdefault('min_withdraw', MIN_WITHDRAW)
    data.setdefault('users', {})
    data.setdefault('accounts', [])
    data.setdefault('withdrawals', [])
    return data


def save_data(data):
    with open(DATA_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)


def random_suffix(length=6):
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=length))


def get_effective_rate(data, username):
    u = data['users'].get(username, {})
    return float(u.get('rate', data.get('default_rate', 17.0)))


def get_user_balances(data, username):
    u = data['users'].get(username, {})
    earned_own = round(float(u.get('earned_own', 0.0)), 2)
    earned_ref = round(float(u.get('earned_ref', 0.0)), 2)
    total_earned = round(earned_own + earned_ref, 2)

    pending_wd = round(sum(
        float(w.get('amount', 0.0))
        for w in data.get('withdrawals', [])
        if w.get('username') == username and w.get('status') == 'Pending'
    ), 2)
    paid_wd = round(sum(
        float(w.get('amount', 0.0))
        for w in data.get('withdrawals', [])
        if w.get('username') == username and w.get('status') == 'Paid'
    ), 2)
    available = max(0.0, round(total_earned - pending_wd - paid_wd, 2))
    return {
        'earned_own': earned_own,
        'earned_ref': earned_ref,
        'total_earned': total_earned,
        'pending_withdraw': pending_wd,
        'paid_withdraw': paid_wd,
        'available_balance': available
    }


def require_auth(role=None):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            auth = request.headers.get('Authorization', '')
            token = auth.replace('Bearer ', '').strip()
            sess = SESSIONS.get(token)
            if not sess:
                return jsonify({'ok': False, 'error': 'Unauthorized. Please login again.'}), 401
            if role and sess['role'] != role:
                return jsonify({'ok': False, 'error': 'Forbidden. Admin access required.'}), 403
            request.user = sess
            return f(*args, **kwargs)
        return wrapper
    return decorator


@app.route('/')
def home():
    return send_from_directory('.', 'index.html')


@app.route('/api/auth/login', methods=['POST'])
def login():
    body = request.get_json(force=True) or {}
    username = str(body.get('username', '')).strip()
    password = str(body.get('password', '')).strip()
    ref = str(body.get('ref', '')).strip()

    if not username or not password:
        return jsonify({'ok': False, 'error': 'Username and password required.'}), 400

    if username == ADMIN_USER and password == ADMIN_PASS:
        token = secrets.token_hex(24)
        SESSIONS[token] = {'username': username, 'role': 'admin'}
        return jsonify({'ok': True, 'token': token, 'username': username, 'role': 'admin'})

    data = load_data()
    users = data['users']

    if username in users:
        if users[username]['password'] != password:
            return jsonify({'ok': False, 'error': 'Invalid password.'}), 401
        token = secrets.token_hex(24)
        SESSIONS[token] = {'username': username, 'role': 'user'}
        return jsonify({'ok': True, 'token': token, 'username': username, 'role': 'user'})

    if not ref:
        return jsonify({'ok': False, 'error': 'Invite-only platform. A valid Referral / Invite Code is required to sign up.'}), 403

    if ref == ADMIN_INVITE_CODE or ref == ADMIN_USER:
        parent = None
        base_rate = float(data.get('default_rate', 17.0))
    elif ref in users:
        parent = ref
        base_rate = get_effective_rate(data, parent)
    else:
        return jsonify({'ok': False, 'error': 'Invalid Invite / Referral Code.'}), 403

    users[username] = {
        'password': password,
        'parent': parent,
        'rate': base_rate,
        'earned_own': 0.0,
        'earned_ref': 0.0,
        'created_at': datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    }
    save_data(data)

    token = secrets.token_hex(24)
    SESSIONS[token] = {'username': username, 'role': 'user'}
    return jsonify({'ok': True, 'token': token, 'username': username, 'role': 'user'})


@app.route('/api/dashboard', methods=['GET'])
@require_auth()
def dashboard():
    data = load_data()
    username = request.user['username']
    role = request.user['role']
    all_accounts = data['accounts']

    if role == 'admin':
        visible = all_accounts
        my_rate = float(data.get('default_rate', 17.0))
        balances = {
            'earned_own': 0.0,
            'earned_ref': 0.0,
            'total_earned': round(sum(float(u.get('earned_own', 0)) + float(u.get('earned_ref', 0)) for u in data['users'].values()), 2),
            'pending_withdraw': round(sum(float(w.get('amount', 0)) for w in data['withdrawals'] if w.get('status') == 'Pending'), 2),
            'paid_withdraw': round(sum(float(w.get('amount', 0)) for w in data['withdrawals'] if w.get('status') == 'Paid'), 2),
            'available_balance': 0.0
        }
        sub_users = [
            {
                'username': uname,
                'parent': u.get('parent') or 'Admin',
                'rate': float(u.get('rate', my_rate)),
                'earned_own': round(float(u.get('earned_own', 0.0)), 2),
                'earned_ref': round(float(u.get('earned_ref', 0.0)), 2)
            }
            for uname, u in data['users'].items()
        ]
        visible_withdrawals = sorted(
            data['withdrawals'],
            key=lambda x: (0 if x.get('status') == 'Pending' else 1, x.get('created_at', '')),
            reverse=False
        )
    else:
        u_obj = data['users'].get(username, {})
        my_rate = float(u_obj.get('rate', data.get('default_rate', 17.0)))
        balances = get_user_balances(data, username)
        visible = [a for a in all_accounts if a.get('owner') == username]
        sub_users = [
            {
                'username': uname,
                'parent': username,
                'rate': float(u.get('rate', my_rate)),
                'earned_own': round(float(u.get('earned_own', 0.0)), 2),
                'earned_ref': round(float(u.get('earned_ref', 0.0)), 2)
            }
            for uname, u in data['users'].items()
            if u.get('parent') == username
        ]
        visible_withdrawals = list(reversed([w for w in data['withdrawals'] if w.get('username') == username]))

    total_accounts = len(visible)
    online_count = sum(1 for a in visible if a.get('status') == 'Online')
    pending_count = sum(1 for a in visible if a.get('status') in ['Pending', 'Not Activated'])
    failed_count = sum(1 for a in visible if a.get('status') == 'Failed')

    today_str = datetime.utcnow().strftime('%Y-%m-%d')
    yesterday_str = (datetime.utcnow() - timedelta(days=1)).strftime('%Y-%m-%d')

    daily_map = {}
    for i in range(13, -1, -1):
        daily_map[(datetime.utcnow() - timedelta(days=i)).strftime('%Y-%m-%d')] = 0

    today_count = 0
    yesterday_count = 0
    for a in visible:
        c_date = a.get('created_at', '')[:10]
        if c_date in daily_map:
            daily_map[c_date] += 1
        if c_date == today_str:
            today_count += 1
        if c_date == yesterday_str:
            yesterday_count += 1

    sanitized = []
    for a in visible:
        item = dict(a)
        if role != 'admin':
            item.pop('secret_key', None)
            item.pop('root_email', None)
            item.pop('root_password', None)
        sanitized.append(item)

    return jsonify({
        'ok': True,
        'role': role,
        'username': username,
        'admin_invite_code': ADMIN_INVITE_CODE if role == 'admin' else '',
        'notice': data.get('notice', ''),
        'default_rate': float(data.get('default_rate', 17.0)),
        'min_withdraw': float(data.get('min_withdraw', MIN_WITHDRAW)),
        'my_rate': my_rate,
        'earned_own': balances['earned_own'],
        'earned_ref': balances['earned_ref'],
        'balances': balances,
        'telegram_channel': TELEGRAM_CHANNEL,
        'stats': {
            'total_accounts': total_accounts,
            'online_count': online_count,
            'pending_count': pending_count,
            'failed_count': failed_count,
            'today_count': today_count,
            'yesterday_count': yesterday_count
        },
        'daily': [{'date': k, 'count': v} for k, v in daily_map.items()],
        'accounts': list(reversed(sanitized)),
        'sub_users': sub_users,
        'withdrawals': visible_withdrawals
    })


def provision_one(owner, alias, admin_key, admin_secret, data, root_email='', root_password=''):
    if not admin_key or not admin_secret:
        raise ValueError('Access Key ID and Secret Access Key required.')
    if admin_key.startswith('ABSK'):
        raise ValueError('ABSK keys are not supported. Use IAM Access Key (AKIA...).')

    sts = boto3.client(
        'sts',
        aws_access_key_id=admin_key,
        aws_secret_access_key=admin_secret,
        region_name='us-east-1'
    )
    ident = sts.get_caller_identity()
    aws_account_id = ident.get('Account', 'unknown')

    best_region = 'us-east-1'
    active_models = []
    for reg in ['us-east-1', 'us-west-2']:
        try:
            br = boto3.client(
                'bedrock',
                aws_access_key_id=admin_key,
                aws_secret_access_key=admin_secret,
                region_name=reg
            )
            resp = br.list_foundation_models(byProvider='Anthropic')
            models = [
                m['modelId'] for m in resp.get('modelSummaries', [])
                if m.get('modelLifecycle', {}).get('status') == 'ACTIVE'
            ]
            if models and not active_models:
                best_region = reg
                active_models = models
        except ClientError:
            continue

    iam = boto3.client(
        'iam',
        aws_access_key_id=admin_key,
        aws_secret_access_key=admin_secret,
        region_name=best_region
    )
    iam_user = f"bedrock-api-{random_suffix()}"
    iam.create_user(UserName=iam_user)
    iam.attach_user_policy(
        UserName=iam_user,
        PolicyArn='arn:aws:iam::aws:policy/AmazonBedrockFullAccess'
    )
    key_resp = iam.create_access_key(UserName=iam_user)
    new_key = key_resp['AccessKey']['AccessKeyId']
    new_secret = key_resp['AccessKey']['SecretAccessKey']

    sub_rate = get_effective_rate(data, owner) if owner in data['users'] else float(data.get('default_rate', 17.0))
    parent_name = data['users'].get(owner, {}).get('parent')
    parent_rate = get_effective_rate(data, parent_name) if parent_name else sub_rate
    parent_margin = max(0.0, round(parent_rate - sub_rate, 2)) if parent_name else 0.0

    record = {
        'id': str(uuid.uuid4()),
        'tracking_id': f"AWS-{random.randint(1000, 9999)}",
        'owner': owner,
        'parent': parent_name,
        'alias': alias or 'AWS Account',
        'aws_account_id': aws_account_id,
        'iam_user': iam_user,
        'region': best_region,
        'access_key': new_key,
        'secret_key': new_secret,
        'root_email': root_email,
        'root_password': root_password,
        'models_count': len(active_models),
        'status': 'Pending' if active_models else 'Not Activated',
        'rate_owner': sub_rate,
        'rate_parent_margin': parent_margin,
        'credited': False,
        'archived': False,
        'created_at': datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    }
    return record


@app.route('/api/provision', methods=['POST'])
@require_auth()
def provision():
    body = request.get_json(force=True) or {}
    data = load_data()
    try:
        record = provision_one(
            request.user['username'],
            str(body.get('alias', '')).strip(),
            str(body.get('access_key', '')).strip(),
            str(body.get('secret_key', '')).strip(),
            data,
            str(body.get('root_email', '')).strip(),
            str(body.get('root_password', '')).strip()
        )
        data['accounts'].append(record)
        save_data(data)
        resp_record = dict(record)
        if request.user['role'] != 'admin':
            resp_record.pop('secret_key', None)
            resp_record.pop('root_email', None)
            resp_record.pop('root_password', None)
        return jsonify({'ok': True, 'account': resp_record})
    except ClientError as e:
        return jsonify({'ok': False, 'error': e.response.get('Error', {}).get('Message', str(e))}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/provision/bulk', methods=['POST'])
@require_auth()
def provision_bulk():
    body = request.get_json(force=True) or {}
    lines = str(body.get('lines', '')).splitlines()
    data = load_data()
    results = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(',')]
        if len(parts) < 3:
            results.append({'ok': False, 'line': line[:24], 'error': 'Format: alias,AKIA...,SecretKey[,email,password]'})
            continue
        alias, ak, sk = parts[0], parts[1], parts[2]
        r_email = parts[3] if len(parts) >= 4 else ''
        r_pass = parts[4] if len(parts) >= 5 else ''
        try:
            rec = provision_one(request.user['username'], alias, ak, sk, data, r_email, r_pass)
            data['accounts'].append(rec)
            results.append({'ok': True, 'alias': alias, 'tracking_id': rec['tracking_id']})
        except Exception as e:
            results.append({'ok': False, 'alias': alias, 'error': str(e)})
    save_data(data)
    return jsonify({'ok': True, 'results': results})


@app.route('/api/withdraw/request', methods=['POST'])
@require_auth()
def request_withdraw():
    if request.user['role'] == 'admin':
        return jsonify({'ok': False, 'error': 'Admin cannot request supplier withdrawals.'}), 400
    body = request.get_json(force=True) or {}
    method = str(body.get('method', '')).strip()
    address = str(body.get('address', '')).strip()
    try:
        amount = round(float(body.get('amount', 0)), 2)
    except Exception:
        return jsonify({'ok': False, 'error': 'Invalid amount.'}), 400

    if method not in ['USDT - TRC20', 'USDT - BEP20', 'Binance Pay ID']:
        return jsonify({'ok': False, 'error': 'Select a valid payout method.'}), 400
    if not address:
        return jsonify({'ok': False, 'error': 'Wallet address / Pay ID is required.'}), 400

    data = load_data()
    min_wd = float(data.get('min_withdraw', MIN_WITHDRAW))
    if amount < min_wd:
        return jsonify({'ok': False, 'error': f'Minimum withdrawal is ${min_wd:.2f}.'}), 400

    bal = get_user_balances(data, request.user['username'])
    if amount > bal['available_balance']:
        return jsonify({'ok': False, 'error': f'Insufficient balance. Available: ${bal["available_balance"]:.2f}.'}), 400

    wd = {
        'id': str(uuid.uuid4()),
        'username': request.user['username'],
        'method': method,
        'address': address,
        'amount': amount,
        'status': 'Pending',
        'note': '',
        'created_at': datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S'),
        'updated_at': ''
    }
    data['withdrawals'].append(wd)
    save_data(data)
    return jsonify({'ok': True, 'withdrawal': wd})


@app.route('/api/admin/withdraw/update', methods=['POST'])
@require_auth(role='admin')
def admin_update_withdraw():
    body = request.get_json(force=True) or {}
    wd_id = body.get('id')
    status = body.get('status')
    note = str(body.get('note', '')).strip()
    if status not in ['Paid', 'Rejected']:
        return jsonify({'ok': False, 'error': 'Invalid status.'}), 400

    data = load_data()
    for w in data['withdrawals']:
        if w['id'] == wd_id:
            w['status'] = status
            w['note'] = note
            w['updated_at'] = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
            save_data(data)
            return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Withdrawal request not found.'}), 404


@app.route('/api/admin/status', methods=['POST'])
@require_auth(role='admin')
def update_status():
    body = request.get_json(force=True) or {}
    acc_id = body.get('id')
    new_status = body.get('status')
    if new_status not in ['Pending', 'Not Activated', 'Online', 'Failed']:
        return jsonify({'ok': False, 'error': 'Invalid status.'}), 400

    data = load_data()
    for a in data['accounts']:
        if a['id'] == acc_id:
            a['status'] = new_status
            if new_status == 'Online' and not a.get('credited'):
                owner = a.get('owner')
                parent = a.get('parent')
                r_own = float(a.get('rate_owner', 0.0))
                r_mar = float(a.get('rate_parent_margin', 0.0))
                if owner in data['users']:
                    data['users'][owner]['earned_own'] = round(float(data['users'][owner].get('earned_own', 0.0)) + r_own, 2)
                if parent and parent in data['users'] and r_mar > 0:
                    data['users'][parent]['earned_ref'] = round(float(data['users'][parent].get('earned_ref', 0.0)) + r_mar, 2)
                a['credited'] = True
            save_data(data)
            return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Account not found.'}), 404


@app.route('/api/rate/update', methods=['POST'])
@require_auth()
def update_rate():
    body = request.get_json(force=True) or {}
    target_user = str(body.get('username', '')).strip()
    try:
        new_rate = round(float(body.get('rate')), 2)
    except Exception:
        return jsonify({'ok': False, 'error': 'Invalid rate.'}), 400

    data = load_data()
    if request.user['role'] == 'admin':
        if target_user == '__DEFAULT__':
            if new_rate < 0:
                return jsonify({'ok': False, 'error': 'Rate must be >= 0.'}), 400
            data['default_rate'] = new_rate
            save_data(data)
            return jsonify({'ok': True})
        if target_user not in data['users']:
            return jsonify({'ok': False, 'error': 'User not found.'}), 404
        data['users'][target_user]['rate'] = max(0.0, new_rate)
        save_data(data)
        return jsonify({'ok': True})

    parent = request.user['username']
    if target_user not in data['users'] or data['users'][target_user].get('parent') != parent:
        return jsonify({'ok': False, 'error': 'You can only edit your own referred suppliers.'}), 403
    parent_rate = get_effective_rate(data, parent)
    if new_rate < 0 or new_rate > parent_rate:
        return jsonify({'ok': False, 'error': f'Rate must be between $0 and your rate (${parent_rate}).'}), 400
    data['users'][target_user]['rate'] = new_rate
    save_data(data)
    return jsonify({'ok': True})


@app.route('/api/admin/notice', methods=['POST'])
@require_auth(role='admin')
def update_notice():
    body = request.get_json(force=True) or {}
    data = load_data()
    data['notice'] = str(body.get('notice', '')).strip()
    save_data(data)
    return jsonify({'ok': True})


@app.route('/api/admin/export', methods=['GET'])
@require_auth(role='admin')
def export_csv():
    data = load_data()
    lines = ['tracking_id,owner,parent,alias,region,access_key,secret_key,root_email,root_password,status,owner_rate,parent_margin,created_at']
    for a in data['accounts']:
        lines.append(
            f"{a['tracking_id']},{a['owner']},{a.get('parent') or ''},{a['alias']},{a['region']},{a['access_key']},{a['secret_key']},{a.get('root_email','')},{a.get('root_password','')},{a['status']},{a.get('rate_owner',0)},{a.get('rate_parent_margin',0)},{a['created_at']}"
        )
    return Response(
        '\n'.join(lines),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=nexus_bedrock_keys.csv'}
    )


@app.route('/api/accounts/archive', methods=['POST'])
@require_auth()
def toggle_archive():
    body = request.get_json(force=True) or {}
    acc_id = body.get('id')
    data = load_data()
    for a in data['accounts']:
        if a['id'] == acc_id and (request.user['role'] == 'admin' or a['owner'] == request.user['username']):
            a['archived'] = not a.get('archived', False)
            save_data(data)
            return jsonify({'ok': True, 'archived': a['archived']})
    return jsonify({'ok': False, 'error': 'Account not found.'}), 404


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)

