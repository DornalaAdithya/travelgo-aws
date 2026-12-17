import os
import re
import secrets
import uuid
import datetime
from decimal import Decimal
from flask import Flask, render_template, request, redirect, session, jsonify, url_for
from werkzeug.security import generate_password_hash, check_password_hash
import boto3
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

app = Flask(__name__)

# SECURITY: Set FLASK_SECRET_KEY in environment for persistent sessions across Gunicorn workers
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)

# ---------------- AWS CONNECTION ----------------
# Rely on EC2 IAM Roles in production rather than hardcoded credentials
REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
USERS_TABLE_NAME = os.environ.get("USERS_TABLE", "travel-users")
BOOKINGS_TABLE_NAME = os.environ.get("BOOKINGS_TABLE", "bookings")
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")

dynamodb = boto3.resource('dynamodb', region_name=REGION)
sns = boto3.client('sns', region_name=REGION)

users_table = dynamodb.Table(USERS_TABLE_NAME)
bookings_table = dynamodb.Table(BOOKINGS_TABLE_NAME)

VALID_SEATS = {str(i) for i in range(1, 21)}
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# ---------------- STATIC DATA ----------------
bus_data = [
    {"id": "B1", "name": "Super Luxury Bus", "source": "Hyderabad", "dest": "Bangalore", "category": "AC Sleeper", "price": 800},
    {"id": "B2", "name": "Express Bus", "source": "Chennai", "dest": "Hyderabad", "category": "AC Seater", "price": 700}
]
train_data = [
    {"id": "T1", "name": "Rajdhani Express", "source": "Hyderabad", "dest": "Delhi", "category": "2nd AC", "price": 1500},
    {"id": "T2", "name": "Shatabdi Express", "source": "Chennai", "dest": "Bangalore", "category": "3rd AC", "price": 900}
]
flight_data = [
    {"id": "F1", "name": "Indigo 6E203", "source": "Hyderabad", "dest": "Dubai", "category": "Economy", "price": 8500},
    {"id": "F2", "name": "Air India AI102", "source": "Delhi", "dest": "Singapore", "category": "Business Class", "price": 9500}
]
hotel_data = [
    {"id": "H1", "name": "Grand Palace", "city": "Chennai", "type": "Luxury", "price": 4000},
    {"id": "H2", "name": "Budget Inn", "city": "Hyderabad", "type": "Budget", "price": 1500}
]

# ---------------- HELPER FUNCTIONS ----------------

def get_transport_info(t_id):
    """Identifies the service type, authoritative price, and details based on the ID."""
    all_services = [
        ('Bus', bus_data),
        ('Train', train_data),
        ('Flight', flight_data),
    ]

    for service_type, service_list in all_services:
        for item in service_list:
            if item['id'] == t_id:
                return {
                    'id': item['id'],
                    'type': service_type,
                    'name': item['name'],
                    'category': item['category'],
                    'source': item['source'],
                    'destination': item['dest'],
                    'price': item['price'],
                    'details': f"{item['name']} ({item['source']} - {item['dest']})"
                }

    for h in hotel_data:
        if h['id'] == t_id:
            return {
                'id': h['id'],
                'type': 'Hotel',
                'name': h['name'],
                'category': h['type'],
                'source': h['city'],
                'destination': h['city'],
                'price': h['price'],
                'details': f"{h['name']} in {h['city']} ({h['type']})"
            }

    return None


def normalize_travel_date(raw_date):
    """Returns a valid YYYY-MM-DD date string, defaulting to today."""
    if raw_date:
        try:
            parsed = datetime.date.fromisoformat(raw_date.strip())
            if parsed >= datetime.date.today():
                return parsed.isoformat()
        except ValueError:
            pass
    return datetime.date.today().isoformat()


def get_booked_seats(transport_id, travel_date):
    """Returns a set of already-booked seat/room numbers for a given transport and date."""
    booked = set()
    try:
        filter_expr = Attr('transport_id').eq(transport_id) & Attr('date').eq(travel_date)
        response = bookings_table.scan(FilterExpression=filter_expr)
        items = response.get('Items', [])
        while 'LastEvaluatedKey' in response:
            response = bookings_table.scan(
                FilterExpression=filter_expr,
                ExclusiveStartKey=response['LastEvaluatedKey']
            )
            items.extend(response.get('Items', []))
        for item in items:
            for s in str(item.get('seat', '')).split(','):
                s_clean = s.strip()
                if s_clean in VALID_SEATS:
                    booked.add(s_clean)
    except Exception as e:
        print(f"Booked seats lookup error: {e}")
    return booked


# ---------------- ROUTES ----------------

@app.route('/health')
def health():
    return jsonify({"status": "ok"}), 200


@app.route('/')
def home():
    return render_template("index.html", logged_in=('user' in session), name=session.get('name', ''))


@app.route('/register', methods=['GET', 'POST'])
def register():
    if 'user' in session:
        return redirect('/dashboard')

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        name = request.form.get('name', '').strip()
        password = request.form.get('password', '')

        if not email or not name or not password:
            return render_template("register.html", error="All fields are required.")
        if not EMAIL_REGEX.match(email):
            return render_template("register.html", error="Please enter a valid email address.")
        if len(password) < 6:
            return render_template("register.html", error="Password must be at least 6 characters long.")

        try:
            users_table.put_item(
                Item={
                    'email': email,
                    'name': name,
                    'password': generate_password_hash(password),
                    'logins': 0
                },
                ConditionExpression='attribute_not_exists(email)'
            )
            return redirect('/login?registered=1')
        except ClientError as e:
            if e.response['Error']['Code'] == 'ConditionalCheckFailedException':
                return render_template("register.html", error="An account with this email already exists.")
            return render_template("register.html", error="Registration failed. Please try again.")
        except Exception as e:
            print(f"Registration error: {e}")
            return render_template("register.html", error="Registration failed. Please try again.")
    return render_template("register.html")


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user' in session:
        return redirect('/dashboard')

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        if not email or not password:
            return render_template("login.html", error="Email and password are required.")
        try:
            response = users_table.get_item(Key={'email': email})
            user = response.get('Item')
            if user and check_password_hash(user['password'], password):
                session['user'] = user['email']
                session['name'] = user['name']
                try:
                    users_table.update_item(
                        Key={'email': email},
                        UpdateExpression='ADD logins :inc',
                        ExpressionAttributeValues={':inc': 1}
                    )
                except Exception as e:
                    print(f"Login count update error: {e}")
                return redirect('/dashboard')
            return render_template("login.html", error="Invalid email or password.")
        except Exception as e:
            print(f"Login error: {e}")
            return render_template("login.html", error="Unable to sign in right now. Please try again.")

    message = "Account created successfully! Please log in." if request.args.get('registered') == '1' else None
    return render_template("login.html", message=message)


@app.route('/dashboard')
def dashboard():
    if 'user' not in session:
        return redirect('/login')

    bookings = []
    db_error = None
    # Using Query with GSI 'email-index' on the Bookings table
    try:
        response = bookings_table.query(
            IndexName='email-index',
            KeyConditionExpression=Key('email').eq(session['user'])
        )
        bookings = response.get('Items', [])
    except Exception as e:
        print(f"Query Error: {e}. Falling back to scan (Not recommended for prod)")
        try:
            response = bookings_table.scan(FilterExpression=Attr('email').eq(session['user']))
            bookings = response.get('Items', [])
        except Exception as scan_err:
            print(f"Scan Error: {scan_err}")
            db_error = "Could not load your bookings right now."

    bookings.sort(key=lambda b: str(b.get('date', '')), reverse=True)
    return render_template(
        "dashboard.html",
        name=session.get('name') or 'User',
        bookings=bookings,
        error=db_error
    )


@app.route('/bus')
def bus():
    return render_template("bus.html", buses=bus_data, today=datetime.date.today().isoformat())


@app.route('/train')
def train():
    return render_template("train.html", trains=train_data, today=datetime.date.today().isoformat())


@app.route('/flight')
def flight():
    return render_template("flight.html", flights=flight_data, today=datetime.date.today().isoformat())


@app.route('/hotels')
def hotels():
    return render_template("hotels.html", hotels=hotel_data, today=datetime.date.today().isoformat())


@app.route('/seat/<transport_id>')
def seat(transport_id):
    if 'user' not in session:
        return redirect('/login')
    info = get_transport_info(transport_id)
    if not info:
        return redirect('/dashboard')

    travel_date = normalize_travel_date(request.args.get('date'))
    booked_seats = get_booked_seats(transport_id, travel_date)
    return render_template(
        "seat.html",
        id=transport_id,
        info=info,
        price=info['price'],
        travel_date=travel_date,
        booked_seats=booked_seats,
        error=request.args.get('error')
    )


@app.route('/book', methods=['POST'])
def book():
    if 'user' not in session:
        return redirect('/login')

    t_id = request.form.get('transport_id', '').strip()
    info = get_transport_info(t_id)
    if not info:
        return redirect('/dashboard')

    travel_date = normalize_travel_date(request.form.get('date'))

    raw_seats = request.form.get('seat', '')
    seen = set()
    seat_list = []
    for s in raw_seats.split(','):
        seat_num = s.strip()
        if seat_num in VALID_SEATS and seat_num not in seen:
            seen.add(seat_num)
            seat_list.append(seat_num)

    if not seat_list:
        return redirect(url_for('seat', transport_id=t_id, date=travel_date, error="Please select at least one seat."))

    booked_seats = get_booked_seats(t_id, travel_date)
    conflict = [s for s in seat_list if s in booked_seats]
    if conflict:
        return redirect(
            url_for(
                'seat',
                transport_id=t_id,
                date=travel_date,
                error=f"Seat(s) {', '.join(conflict)} already booked for {travel_date}."
            )
        )

    total_price = info['price'] * len(seat_list)

    session['booking_flow'] = {
        'transport_id': t_id,
        'type': info['type'],
        'category': info['category'],
        'source': info['source'],
        'destination': info['destination'],
        'details': info['details'],
        'seat': ', '.join(seat_list),
        'seat_list': seat_list,
        'price': total_price,
        'date': travel_date
    }
    return render_template("payment.html", booking=session['booking_flow'])


@app.route('/payment', methods=['GET', 'POST'])
def payment():
    if 'user' not in session or 'booking_flow' not in session:
        return redirect('/dashboard')

    flow = session['booking_flow']

    if request.method == 'GET':
        return render_template("payment.html", booking=flow)

    method = request.form.get('method', '').strip()
    reference = request.form.get('reference', '').strip()
    promo_code = request.form.get('promo_code', '').strip().upper()

    if not method or not reference:
        return render_template("payment.html", booking=flow, error="Please select a payment method and enter a transaction reference.")

    final_price = flow['price']
    discount_applied = None
    if promo_code:
        if promo_code == 'TRAVEL30' and flow['type'] == 'Bus':
            final_price = round(flow['price'] * 0.7)
            discount_applied = 'TRAVEL30 (30% off)'
        else:
            return render_template(
                "payment.html",
                booking=flow,
                error="Invalid promo code. TRAVEL30 applies to Bus bookings only."
            )

    booked_seats = get_booked_seats(flow['transport_id'], flow['date'])
    conflict = [s for s in flow.get('seat_list', []) if s in booked_seats]
    if conflict:
        session.pop('booking_flow', None)
        return redirect(
            url_for(
                'seat',
                transport_id=flow['transport_id'],
                date=flow['date'],
                error=f"Seat(s) {', '.join(conflict)} were just booked. Please pick another."
            )
        )

    booking_id = str(uuid.uuid4())[:8].upper()
    booking_data = {
        'booking_id': booking_id,
        'email': session['user'],
        'transport_id': flow['transport_id'],
        'type': flow['type'],
        'category': flow.get('category', ''),
        'source': flow['source'],
        'destination': flow['destination'],
        'details': flow['details'],
        'seat': flow['seat'],
        'date': flow['date'],
        'price': Decimal(str(final_price)),
        'payment_method': method,
        'payment_reference': reference,
    }
    if discount_applied:
        booking_data['promo_code'] = discount_applied

    try:
        bookings_table.put_item(Item=booking_data)
    except Exception as e:
        print(f"DynamoDB PutItem Error: {e}")
        return render_template("payment.html", booking=flow, error="Could not save booking. Please try again.")

    if SNS_TOPIC_ARN:
        try:
            sns.publish(
                TopicArn=SNS_TOPIC_ARN,
                Subject="TravelGo Booking Confirmed",
                Message=(
                    f"Booking ID: {booking_id}\n"
                    f"Type: {booking_data['type']}\n"
                    f"Details: {booking_data['details']}\n"
                    f"Date: {booking_data['date']}\n"
                    f"Seats: {booking_data['seat']}\n"
                    f"Total Paid: Rs. {booking_data['price']}"
                )
            )
        except Exception as e:
            print(f"SNS Error: {e}")

    session.pop('booking_flow', None)
    return redirect(url_for('view_ticket', booking_id=booking_id))


@app.route('/ticket/<booking_id>')
def view_ticket(booking_id):
    if 'user' not in session:
        return redirect('/login')

    try:
        response = bookings_table.get_item(Key={'booking_id': booking_id})
        booking = response.get('Item')
    except Exception as e:
        print(f"Ticket fetch error: {e}")
        booking = None

    if not booking or booking.get('email') != session['user']:
        return redirect('/dashboard')

    return render_template("ticket.html", booking=booking)


@app.route('/remove_booking', methods=['POST'])
def remove_booking():
    if 'user' not in session:
        return redirect('/login')

    booking_id = request.form.get('booking_id', '').strip()
    if booking_id:
        try:
            bookings_table.delete_item(
                Key={'booking_id': booking_id},
                ConditionExpression=Attr('email').eq(session['user'])
            )
        except ClientError as e:
            print(f"Delete booking error: {e}")

    return redirect('/dashboard')


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/')


@app.errorhandler(404)
def page_not_found(e):
    return redirect('/')


@app.errorhandler(500)
def server_error(e):
    return render_template("index.html", logged_in=('user' in session), name=session.get('name', '')), 500


if __name__ == '__main__':
    # Running on 0.0.0.0 for local/EC2 testing; use Gunicorn in production
    app.run(host='0.0.0.0', port=5000, debug=False)
