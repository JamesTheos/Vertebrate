from flask import Flask, app, render_template, jsonify, request, abort, send_from_directory, redirect, url_for
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_sqlalchemy import SQLAlchemy
import sqlite3
from confluent_kafka import Consumer, Producer, KafkaError, OFFSET_BEGINNING, TopicPartition
from confluent_kafka import KafkaException
from confluent_kafka.admin import AdminClient, NewTopic
#from LLM_Consumer import get_kafka_data
#from Neo4j import get_neo4j_data
from datetime import datetime, timedelta, timezone
## Import the blueprints from the other modules
from product_analytics_app import product_analytics_app
from DesignSpaceApp import design_space_app  # Import the blueprint from the DesignSpaceApp module
from process_qbd_analysis import process_qbd_analysis  # Import the process QbD analysis blueprint
from consumeWorkflows import consumeWorkflows, get_all_workflows_route as get_all_workflows
from colorsettings import colorsettings
from demo_consumer import tempConsumerChatbot
from auth import auth
from models import db, User, Role, RolePermission, Permission, Subscriptions
from werkzeug.security import generate_password_hash
from functools import wraps
from timeout import register_timeout_hook, session_idle_minutes
from subscriptions import check_subscription,subscriptions
from audit_trail import log_audit, log_field_change
from utils import permission_required
import data_hub as data_hub_store
from core import events as core_events
from data_hub import data_hub
from aas_api import aas_bp

# User-defined Roles


#Dictionary for user-defined roles
Created_Roles = {}    

#from Nexus2PLC import nexus2plc

import threading
import json
import os
import secrets
import time
import sys

# Load the configuration for the ISA95 model
config_path = os.path.join(os.path.dirname(__file__), 'config.json')
with open(config_path) as config_file:
        config = json.load(config_file)
    
# Determine Kafka bootstrap servers from env or config
Kafkaserver = os.environ.get('KAFKASERVER', config.get('Kafkaserver', 'localhost:9092'))
# When running inside Docker, we want to keep Docker-internal hostnames like 'kafka:29092'.
# Allow overriding this behavior on the host by not setting IN_DOCKER.
IN_DOCKER = os.environ.get('IN_DOCKER', '').lower() in ['1', 'true', 'yes']
if isinstance(Kafkaserver, str) and Kafkaserver.startswith('kafka:') and not IN_DOCKER:
    print(f"Warning: KAFKASERVER='{Kafkaserver}' is a Docker-internal hostname. Using host address from config instead.")
    Kafkaserver = config.get('Kafkaserver', 'localhost:9092')

clusterid = os.environ.get('CLUSTERID', config.get('clusterid'))
enterprise = config['enterprise']
site = config['site']
area = config['area']
process_cell = config['process_cell']
unit= config['unit'] 

# Get clusterid saved in Database
_DB_URL_ENV = os.environ.get('DATABASE_URL') or os.environ.get('SQLALCHEMY_DATABASE_URI')
if _DB_URL_ENV:
    # When using external DB (e.g., Postgres in Docker), defer to runtime DB and default to current config
    cluster_id_temp = clusterid
else:
    db_path = os.path.join(os.path.dirname(__file__), 'instance', 'UserManagement.db')
    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM metainfo")
        Metainfo = cursor.fetchall()
        if Metainfo and len(Metainfo[0]) > 0:
            cluster_id_temp = Metainfo[0][0]
        else:
            cluster_id_temp = None
        conn.close()
    else:
        cluster_id_temp = None


def is_kafka_available(bootstrap_servers):
    try:
        admin_client = AdminClient({'bootstrap.servers': bootstrap_servers})
        admin_client.list_topics(timeout=3)
        return True
    except KafkaException as e:
        print(f"Kafka not available (KafkaException): {e}")
        return False
    except Exception as e:
        # Fallback for any unexpected non-Kafka exceptions
        print(f"Kafka not available (Unexpected): {e}")
        return False



kafka_cons_conf = {
    'bootstrap.servers': Kafkaserver,
    'group.id': 'flask-consumer-group',
    'auto.offset.reset': 'earliest'
}
kafka_prod_conf = {
    'bootstrap.servers': Kafkaserver
}

consumer = None
producer = None

if is_kafka_available(Kafkaserver):
    try:
        consumer = Consumer(kafka_cons_conf)
    except KafkaException as e:
        print(f"Kafka consumer could not be initialized: {e}")
        consumer = None
    try:
        producer = Producer(kafka_prod_conf)
    except KafkaException as e:
        print(f"Kafka producer could not be initialized: {e}")
        producer = None
else:
    print("Kafka is unavailable. Consumers and producers will not be started.")



def send_to_kafka(topic, value):
    if producer is not None:
        try:
            producer.produce(topic, key="FromUX", value=json.dumps(value).encode('utf-8'))
            producer.flush()
        except KafkaException as e:
            print(f"Kafka error (KafkaException): {e}")
        except Exception as e:
            # Fallback for non-Kafka related exceptions
            print(f"Kafka error (Unexpected): {e}")
    else:
        print(f"Kafka producer unavailable, message for topic '{topic}' not sent: {value}")


# Live order and workflow state. PLC / UX values live in the core event store (core.events).
data_store = {
    'ISPESelectPhase1': [],
    'manufacturing_orders': [],
    'order-management': [],
    'workflows': []
}

# Every topic the app needs on the broker: the data hub topics plus the UX-only ones
KAFKA_TOPICS = list(data_hub_store.TOPICS) + [t for t in data_store if t not in data_hub_store.TOPICS]

#Add topics if they dont exist
def create_topics_if_not_exist(bootstrap_servers, topics):
    admin_client = AdminClient({'bootstrap.servers': bootstrap_servers})
    existing_topics = admin_client.list_topics(timeout=10).topics.keys()

    # Erstellen Sie nur Topics, die noch nicht existieren
    new_topics = [NewTopic(topic, num_partitions=1, replication_factor=1) for topic in topics if topic not in existing_topics]

    if new_topics:
        futures = admin_client.create_topics(new_topics)
        for topic, future in futures.items():
            try:
                future.result()  
                print(f"Topic '{topic}' created.")
            except KafkaException as e:
                print(f"Error when creating Topic (KafkaException): '{topic}': {e}")
            except Exception as e:
                print(f"Error when creating Topic (Unexpected): '{topic}': {e}")
    else:
        print("All topics registered.")


def consume_messages():
    global data_store
    print("App: Starting consume_messages thread", flush=True)  # Initial print statement

    # Assign every partition directly from the beginning instead of joining the consumer group:
    # this consumer always replays the full history, and a group join after a restart can wait
    # ~45 s for the previous (uncleanly stopped) member.
    topics = ['ISPEScene1', 'ISPEScene2','ISPEMTemp','ISPESpeed','ISPEPressure','ISPEAmbTemp','ISPEStartPhase1', 'manufacturing_orders']
    metadata = consumer.list_topics(timeout=10)
    partitions = [TopicPartition(topic, p, OFFSET_BEGINNING)
                  for topic in topics if topic in metadata.topics
                  for p in metadata.topics[topic].partitions]
    consumer.assign(partitions)
    #tbd: Scene1, Scene2 Start, needed?
    while True:
        try:
            msg = consumer.poll(timeout=1.0)
            if msg is None:
                ##print("message empty", flush=True)  # Debugging log
                continue
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    continue
                else:
                    print(msg.error(), flush=True)
                    break
            topic = msg.topic()
            data = json.loads(msg.value().decode('utf-8'))
            timestamp = msg.timestamp()[1]  # Get the timestamp from the message
            kafka_key = msg.key().decode('utf-8', errors='replace') if msg.key() else None
            # Keep the full event in the core event store
            data_hub_store.record_event(topic, kafka_key, timestamp, data)

            if topic == 'manufacturing_orders':
                existing_order = next((order for order in data_store[topic] if order['orderNumber'] == data['orderNumber'] and order['product'] == data['product']), None)
                if existing_order:
                # Replace the existing order with the new data and timestamp
                    existing_order.update({
                        'timestamp': timestamp,
                        'status': data['status']
                    })
                    if data.get('startedAt'):
                        existing_order['startedAt'] = data['startedAt']
                else:
                    data_store[topic].append(data)
            #print(f"New data for {topic}: {data['value']} at {timestamp}", flush=True)  # Debugging log
        except KafkaException as e:
            print("KafkaException in APP:Consume_Messages:", e, flush=True)
            pass
        except Exception as e:
            print("Exception in APP:Consume_Messages:", e, flush=True)
            pass


def run_core_ingest():
    """Body of the core ingest thread (E03-S3): make sure the topics exist, then consume.

    Topics are created first so a fresh broker has every topic before consume_messages
    assigns partitions (it only assigns topics that already exist)."""
    try:
        create_topics_if_not_exist(Kafkaserver, KAFKA_TOPICS)
    except Exception as e:
        print(f"Warning: could not create Kafka topics before ingest: {e}", flush=True)
    consume_messages()


def create_app():
# Create Flask application with custom static folder
    app = Flask(__name__)

    # Determine database URL (prefer env for containerized DB)
    db_url = os.environ.get('DATABASE_URL') or os.environ.get('SQLALCHEMY_DATABASE_URI')
    if not db_url:
        # Use SQLite file in code/instance as fallback for local development
        instance_dir = os.path.join(os.path.dirname(__file__), 'instance')
        os.makedirs(instance_dir, exist_ok=True)
        db_file = os.path.join(instance_dir, 'UserManagement.db')
        # SQLAlchemy SQLite URI must use forward slashes
        db_url = 'sqlite:///' + db_file.replace('\\', '/')
    app.config['SQLALCHEMY_DATABASE_URI'] = db_url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    # Session-signing key: source from the environment.  Falling back to a
    # generated key keeps dev/test working, but it is ephemeral — sessions won't
    # survive a restart unless SECRET_KEY is set, so set it in any real deploy.
    secret_key = os.environ.get('SECRET_KEY')
    if not secret_key:
        secret_key = secrets.token_hex(32)
        print('WARNING: SECRET_KEY not set — using a generated ephemeral key; '
              'set SECRET_KEY for stable sessions across restarts.', flush=True)
    app.secret_key = secret_key
    # session lifetime: twice the idle timeout, at least 10 min (defaults 5 / 10 min, demo 60 / 120)
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=max(10, 2 * session_idle_minutes()))

    db.init_app(app)


    # Ensure tables exist (idempotent)
    with app.app_context():
        # Create audit_trail schema if it doesn't exist (for 21 CFR Part 11 compliance)
        from sqlalchemy import text
        try:
            db.session.execute(text('CREATE SCHEMA IF NOT EXISTS audit_trail'))
            db.session.commit()
        except Exception as e:
            print(f"Note: Could not create audit_trail schema (may already exist): {e}")
            db.session.rollback()

        # Now create all tables
        db.create_all()

        # 21 CFR Part 11: audit rows must be immutable. Installed here because in Docker
        # (DATABASE_URL set) createDB.py never runs. No-op on SQLite; errors are not swallowed.
        from audit_trail import install_immutability_trigger
        install_immutability_trigger()

        # Seed the default admin on a fresh DB so the app (and the test suite)
        # has a working login.  Idempotent: only runs when User_Admin is absent.
        try:
            if not User.query.filter_by(username='User_Admin').first():
                admin_role = Role.query.filter_by(name='Admin').first()
                if not admin_role:
                    admin_role = Role(name='Admin')
                    db.session.add(admin_role)
                    db.session.flush()
                admin_user = User(
                    username='User_Admin',
                    password=generate_password_hash('12345')
                )
                admin_user.roles.append(admin_role)
                db.session.add(admin_user)
                db.session.commit()
                print("Seeded default admin: User_Admin / 12345", flush=True)
        except Exception as e:
            print(f"Note: Could not seed admin user: {e}", flush=True)
            db.session.rollback()

        # E02: core roles (Guest, Operator, Supervisor, System Administrator, Super User)
        try:
            from core.roles import seed_core_roles
            seed_core_roles()
        except Exception as e:
            print(f"Note: Could not seed core roles: {e}", flush=True)
            db.session.rollback()

    login_manager = LoginManager()
    login_manager.init_app(app)
    app.register_blueprint(auth)

    register_timeout_hook(app)


    @login_manager.unauthorized_handler
    def unauthorized():
        # XHR/API callers (the AAS viewer, the audit dashboard) parse the response
        # as JSON, so answer them with a JSON 401; browser pages go to Home, which
        # asks the guest to log in.
        if request.path.startswith(('/api/', '/audit/api/')):
            return jsonify({'error': 'Authentication required'}), 401
        return redirect(url_for('index'))

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    # Register the blueprints
    app.register_blueprint(product_analytics_app)
    app.register_blueprint(design_space_app)
    app.register_blueprint(process_qbd_analysis)
    app.register_blueprint(consumeWorkflows)
    app.register_blueprint(colorsettings)
    app.register_blueprint(tempConsumerChatbot)
    app.register_blueprint(subscriptions)
    app.register_blueprint(data_hub)
    app.register_blueprint(aas_bp)
#app.register_blueprint(nexus2plc)

    @app.context_processor
    def inject_config():
        config_path = os.path.join(os.path.dirname(__file__), 'appconfig.json')
        with open(config_path) as config_file:
            config = json.load(config_file)
        return dict(appconfig=config)

    @app.context_processor
    def inject_feature_flags():
        """SHOW_CHATBOT=true shows the (unfinished) chatbot button; hidden by default."""
        return dict(show_chatbot=os.environ.get('SHOW_CHATBOT', 'false').lower() in ('1', 'true', 'yes'))

    @app.context_processor
    def inject_user_permissions():
        """Permission keys of the logged-in user's roles (empty for guests), used to build the sidebar."""
        if not current_user.is_authenticated:
            return dict(user_permissions=set())
        from core.roles import user_permission_keys
        return dict(user_permissions=user_permission_keys(current_user))
    
    #######################################################################################
    
    #######################################################################################
    #main route
    
    #One-time check to set the main route based on clusterid
    if clusterid != cluster_id_temp:
        @app.route('/')
        def initial_index_redirect():
            return render_template('initial-index.html')
    else:
        @app.route('/')
        def index_redirect():
            return render_template('index.html')
    @app.route('/initial-index')
    def initial_index():
        return render_template('initial-index.html')

    #@app.route('/')
    @app.route('/index')
    def index():
        return render_template('index.html')
    
    # Stand-alone login page; the Docker HEALTHCHECK calls it (public, 200 when serving)
    @app.route('/login')
    def login_page():
        if current_user.is_authenticated:
            return redirect(url_for('index'))
        return render_template('login.html')

    # Browsers request /favicon.ico directly, regardless of the <link rel="icon"> tags
    @app.route('/favicon.ico')
    def favicon():
        return send_from_directory(app.static_folder, 'favicon.ico', mimetype='image/vnd.microsoft.icon')

    #login-error route
    @app.route('/login-error')
    def Login_error():
        return render_template('login-error.html')
    
    #logout-message route
    @app.route('/logout-message')
    def Logout_message():
        return render_template('logout-message.html')
    
    #Updated User Info route
    @app.route('/updated-user')
    @login_required
    def updated_user():
        return render_template('Updated-User.html')
    
    @app.errorhandler(403)
    def forbidden(e):
        return render_template('access.html'), 403


    #######################################################################################
    #analytics route
    @app.route('/product_analytics')
    @check_subscription('product-analytics')
    @permission_required('product-analytics')
    def product_analytics():
        return render_template('product_analytics.html')

    @app.route('/process-qbd-analysis')
    @check_subscription("process-qbd-analytics")
    @permission_required('process-qbd-analytics')
    def trending():
        return render_template('process-qbd-analysis.html')

    #######################################################################################
    #Orders route
    @app.route('/manufacturing-orders', methods=['GET', 'POST'])
    @check_subscription("manufacturing-orders")
    @permission_required('manufacturing-orders')

    def manufacturing_orders():
        return render_template('manufacturing-orders.html')
    


    @app.route('/order-management', methods=['GET', 'POST'])
    @check_subscription("order-management")    
    @permission_required('order-management')
    def order_management():
        if request.method == 'POST':
            action = request.json.get('action')
            order_id = request.json.get('order_id')
            workflow_name = request.json.get('workflowName')


            if not workflow_name or not order_id or not action:
                return jsonify({'error': 'Missing required fields'}), 400

            # Load the workflow data from the JSON file
            workflow_path = os.path.join(os.path.dirname(__file__), 'workflows', f'{workflow_name}.json')
            if not os.path.exists(workflow_path):
                return jsonify({'error': 'Workflow not found'}), 404

            with open(workflow_path) as workflow_file:
                workflow_data = json.load(workflow_file)

            order_found = False
            for order in data_store['manufacturing_orders']:
                if order['orderNumber'] == order_id:
                    order_found = True
                    old_status = order.get('status', 'Unknown')
                    if action == 'release':
                        order['status'] = 'Released'
                    elif action == 'abort':
                        order['status'] = 'Aborted'
                        for step in workflow_data['options']:
                            for step_action in step.get('actions', []):
                                if step_action.get('external'):
                                    topic = step_action.get('topic')
                                    send_to_kafka(topic, {'value': False, **order})
                    else:
                        return jsonify({'error': 'Invalid action'}), 400
                    send_to_kafka('manufacturing_orders', order)
                    action_past_tense = {'release': 'released', 'abort': 'aborted'}.get(action, action)
                    log_field_change(
                        action_type='UPDATE', record_type='ORDER',
                        record_id=order_id, field_name='status',
                        old_value=old_status, new_value=order['status'],
                        change_reason=f'Order {action_past_tense} by user'
                    )
                    break

            if not order_found:
                return jsonify({'error': 'Order not found'}), 404
            return jsonify({'status': 'Action Completed'}), 200
        return render_template('order-management.html', orders=data_store['manufacturing_orders'])

    @app.route('/data/<topic>')
    @login_required
    def get_data(topic):
        if topic in data_hub_store.VALUE_TOPICS:
            # backwards compatible shape; the full events are served by /api/topic/<topic>/events
            data = [{'timestamp': e['timestamp'], 'value': e['value']} for e in core_events.get_store().history(topic)]
        else:
            data = data_store.get(topic, [])
        #print(f"Serving data for {topic}: {data}", flush=True)  # Debugging log
        return jsonify(data)


    @app.route('/submit-order', methods=['POST'])
    @login_required
    @permission_required('manufacturing-orders')
    def submit_order():
        order_data = request.json
        print(f"Requested Action: {order_data}")
        order_number = order_data.get('orderNumber')
        product = order_data.get('product')
        lot_number = order_data.get('lotNumber')
        workflow = order_data.get('workflow')

        if not order_number or not product or not lot_number:
            return jsonify({'error': 'Missing data'}), 400

        message = {
            'Enterprise': enterprise, 'Site': site, 'Area': area,
            'Process Cell': process_cell, 'Unit': unit,
            'orderNumber': order_number, 'product': product,
            'lotNumber': lot_number, 'workflow': workflow,
            'timestamp': datetime.now().isoformat(), 'status': 'Created'
        }
        print(f"Order Submitted: {message}")
        send_to_kafka('manufacturing_orders', message)

        log_audit(
            action_type='CREATE', record_type='ORDER', record_id=order_number,
            change_reason=f'Manufacturing order created for product {product}, lot {lot_number}'
        )
        return jsonify({'status': 'Order submitted successfully'})


    @app.route('/orders')
    @permission_required('order-management')
    def get_orders():
        orders = data_store.get('manufacturing_orders', [])
        return jsonify(orders)

    #######################################################################################
    #Scada route
    @app.route('/scada')
    @check_subscription("pid")
    @permission_required('pid')
    def scada():
        return render_template('scada.html')
    

    @app.route('/equipment-overview')
    @check_subscription("equipment")
    @permission_required('equipment-overview')
    def equipmentoverview():
        return render_template('equipment-overview.html')

    # AAS viewer: subscription 'aas', permission 'aas_export' (they differ on purpose)
    @app.route('/aas-viewer')
    @login_required
    @check_subscription('aas')
    @permission_required('aas_export')
    def aas_viewer():
        return render_template('aas-viewer.html')


    @app.route('/3d-view')
    @check_subscription("3d-view")
    def view3d():
        return render_template('3d-view.html')

    #######################################################################################
    #design-space route
    @app.route('/design-space-definition')
    @check_subscription("design-space-definition")
    @permission_required('design-space-definition')
    def designspacedefinition():
        return render_template('design-space-definition.html')

    @app.route('/design-space-representation')
    @check_subscription("design-space-representation")
    @permission_required('design-space-representation')
    def designspacerepresentation():
        return render_template('design-space-representation.html')

    ############################################################################################################
    #Workflows route
    @app.route('/batch')
    @check_subscription("batch")
    @permission_required('batch')
    def batch():
        return render_template('batch.html')

    @app.route('/workflow-overview')
    @check_subscription("workflow-overview")
    @permission_required('workflow-overview')
    def workflow_overview():
        workflows = get_all_workflows().json
        relStaCom_orders = [order for order in data_store['manufacturing_orders'] if order['status'] == 'Started']
        print(f"Orders: {relStaCom_orders}")
        print(f"Workflows: {workflows}")
        return render_template('workflow-overview.html', running_orders=relStaCom_orders, workflows=workflows)


    @app.route('/api/released-orders', methods=['GET'])
    @login_required
    @permission_required('process-instructions')
    def get_released_orders():
        released_orders = [order for order in data_store['manufacturing_orders'] if order['status'] == 'Released' or order['status'] == 'Started']
        return jsonify({'orders': released_orders})

    def running_order_info():
        """The order in status Started (most recent), with its step from the server-side step store."""
        running = [o for o in data_store['manufacturing_orders'] if o.get('status') == 'Started']
        if not running:
            return None
        order = max(running, key=lambda o: str(o.get('startedAt') or o.get('timestamp') or ''))
        steps = []
        workflow_path = os.path.join(os.path.dirname(__file__), 'workflows', f"{order.get('workflow')}.json")
        if os.path.exists(workflow_path):
            with open(workflow_path) as workflow_file:
                steps = json.load(workflow_file).get('options') or []
        # current step name, as Process Instructions shows "Current Step"
        step_index = order.get('currentStep')
        step_name = None
        if step_index is not None:
            step_name = steps[step_index].get('option') if step_index < len(steps) else 'Completed'
        return {
            'orderNumber': order.get('orderNumber'),
            'product': order.get('product'),
            'lotNumber': order.get('lotNumber'),
            'workflow': order.get('workflow'),
            'step': step_name,
            'stepIndex': step_index,
            'stepTotal': len(steps),
            'since': order.get('startedAt'),
            'quality': data_hub_store.quality(order.get('product'), order.get('orderNumber')),
        }

    def load_steps(workflow):
        workflow_path = os.path.join(os.path.dirname(__file__), 'workflows', f"{workflow}.json")
        if not os.path.exists(workflow_path):
            return []
        with open(workflow_path) as workflow_file:
            return json.load(workflow_file).get('options') or []

    def iso_to_ms(value):
        try:
            return int(datetime.fromisoformat(value).timestamp() * 1000)
        except (TypeError, ValueError):
            return None

    def order_card(order, now):
        """Running order (or last completed one) for the dashboard: steps, times, out-of-spec seconds."""
        times = data_hub_store.order_times(order.get('orderNumber'))
        started = times.get('Started') or iso_to_ms(order.get('startedAt'))
        finished = times.get('Completed') or times.get('Aborted')
        is_running = order.get('status') == 'Started'
        steps = load_steps(order.get('workflow'))
        current = order.get('currentStep')
        if current is None:
            current = len(steps) if order.get('status') == 'Completed' else (1 if is_running else 0)
        step_times = order.get('stepTimes', {})
        tracker = []
        for i, step in enumerate(steps):
            done_at = iso_to_ms(step_times.get(str(i + 1)))
            if done_at is None and i == 0 and started:
                done_at = started
            if done_at is None and i == len(steps) - 1 and finished and i < current:
                done_at = finished
            tracker.append({'name': step.get('option'),
                            'state': 'done' if i < current else ('current' if i == current else 'next'),
                            'done_at': done_at})
        end = finished if not is_running else now
        return {
            'orderNumber': order.get('orderNumber'),
            'product': order.get('product'),
            'lotNumber': order.get('lotNumber'),
            'workflow': order.get('workflow'),
            'status': order.get('status'),
            'started': started,
            'finished': finished,
            'duration_ms': (end - started) if started and end else None,
            'steps': tracker,
            'out_of_spec_seconds': data_hub_store.out_of_spec_seconds(
                order.get('orderNumber'), order.get('product'), started, end, final=not is_running),
        }

    @app.route('/api/running-order', methods=['GET'])
    @permission_required(*data_hub_store.API_PERMISSIONS, 'process-instructions', 'design-space-representation')
    def get_running_order():
        return jsonify({'running': running_order_info()})

    @app.route('/api/dashboard', methods=['GET'])
    @permission_required(*data_hub_store.API_PERMISSIONS)
    def get_dashboard():
        now = data_hub_store.now_ms()
        orders_by_status = {}
        for order in data_store['manufacturing_orders']:
            orders_by_status[order.get('status')] = orders_by_status.get(order.get('status'), 0) + 1

        plc_events = [e for t in data_hub_store.VALUE_TOPICS
                      if (e := core_events.get_store().latest(t)) and e.get('kafka_key') == 'FromPLC']
        last_plc = max((e['timestamp'] for e in plc_events), default=None)

        events_last_minute = sum(
            sum(1 for e in core_events.get_store().history(t) if now - e['timestamp'] <= 60_000)
            for t in data_hub_store.TOPICS)

        live_values = []
        for topic in ('ISPEMTemp', 'ISPESpeed', 'ISPEPressure', 'ISPEAmbTemp'):
            name, unit, _ = data_hub_store.TOPICS[topic]
            last = core_events.get_store().latest(topic)
            live_values.append({
                'topic': topic, 'name': name, 'unit': unit,
                'value': last['value'] if last else None,
                'display_value': data_hub_store.format_value(topic, last['value']) if last else None,
                'timestamp': last['timestamp'] if last else None,
                'orderNumber': last['message'].get('orderNumber') if last else None,
            })

        running = running_order_info()
        orders = data_store['manufacturing_orders']
        last_activity = lambda o: max(data_hub_store.order_times(o.get('orderNumber')).values(), default=0)
        recent = sorted(orders, key=last_activity, reverse=True)[:6]
        recent_orders = []
        for order in recent:
            times = data_hub_store.order_times(order.get('orderNumber'))
            started = times.get('Started')
            end = times.get('Completed') or times.get('Aborted') or (now if order.get('status') == 'Started' else None)
            recent_orders.append({
                'orderNumber': order.get('orderNumber'), 'product': order.get('product'),
                'lotNumber': order.get('lotNumber'), 'status': order.get('status'),
                'started': started, 'duration_ms': (end - started) if started and end else None,
            })

        # order card: the running order, otherwise the last completed one
        card_order = None
        if running:
            card_order = next((o for o in orders if o.get('orderNumber') == running['orderNumber']), None)
        else:
            completed = [o for o in orders if o.get('status') == 'Completed']
            if completed:
                card_order = max(completed, key=last_activity)
        card = order_card(card_order, now) if card_order else None

        product = card_order.get('product') if card_order else None
        design = data_hub_store.design_space(product)
        since = now - 5 * 60_000
        for value in live_values:
            value['series'] = data_hub_store.series(value['topic'], since)
            value['band'] = design['band'].get(value['topic']) if design else None

        return jsonify({
            'server_time': now,
            'orders_by_status': orders_by_status,
            'running': running,
            'order_card': card,
            'design_space': design['name'] if design else None,
            'recent_orders': recent_orders,
            'recent_events': data_hub_store.recent_feed(8),
            'health': data_hub_store.health(),
            'plc': {'last_event': last_plc, 'age_ms': now - last_plc if last_plc else None},
            'events_last_minute': events_last_minute,
            'live_values': live_values,
            'path': [{'level': level, 'name': name} for level, name in data_hub_store.ISA95_PATH],
        })

    @app.route('/api/order-status', methods=['GET'])
    @login_required
    @permission_required('order-management', 'workflow-overview')
    def get_orderOverview():
        return jsonify({'ordersOverview': data_store['manufacturing_orders']})




    @app.route('/api/workflows', methods=['POST'])
    @login_required
    @permission_required('process-instructions')
    def workflow_steps():
        try:
            data = request.json
            workflow_name = data.get('workflow_name')
            order_number = data.get('orderNumber')
            current_step_index = data.get('currentStep')
            button_pressed = data.get('action')

            if not workflow_name or not order_number or current_step_index is None or not button_pressed:
                return jsonify({'error': 'Missing required fields'}), 400

            # Load the workflow data from the JSON file
            workflow_path = os.path.join(os.path.dirname(__file__), 'workflows', f'{workflow_name}.json')
            if not os.path.exists(workflow_path):
                return jsonify({'error': 'Workflow not found'}), 404

            with open(workflow_path) as workflow_file:
                workflow_data = json.load(workflow_file)

            # Index each step in the workflow starting from 0
            for index, step in enumerate(workflow_data.get('options', [])):
                step['stepIndex'] = index + 1

            total_steps = len(workflow_data.get('options', []))
            if total_steps == 0:
                return jsonify({'error': 'No steps found in the workflow'}), 400

            # Start time of the order, set before the 'Started' message is published so it survives restarts
            if current_step_index == 1:
                for order in data_store['manufacturing_orders']:
                    if order['orderNumber'] == order_number:
                        order['startedAt'] = datetime.now(timezone.utc).isoformat()

            # Handle the first step of the workflow
            if current_step_index == 1 and total_steps > 1:
                for order in data_store['manufacturing_orders']:
                    if order['orderNumber'] == order_number:
                        order['status'] = 'Started'
                        order['timestamp'] = datetime.now(timezone.utc).isoformat()
                        for actions in workflow_data['options'][0].get('actions', []):
                            if actions.get('action') == button_pressed:
                                if actions.get('external'):
                                    topic = actions.get('topic')
                                    external_action = actions.get('externalAction')
                                    send_to_kafka(topic, {'value': external_action, **order})

                                    #Demo adaptation to add second action
                                    if topic == 'ISPEScene1':
                                        if external_action == True:
                                            send_to_kafka('ISPEScene2', {'value': False, **order})
                                        elif external_action == False:   
                                            send_to_kafka('ISPEScene2', {'value': True, **order})

                                    elif topic == 'ISPEScene2':
                                        if external_action == True:
                                            send_to_kafka('ISPEScene1', {'value': False, **order})
                                        elif external_action == False:   
                                            send_to_kafka('ISPEScene1', {'value': True, **order})
                                    break
                        send_to_kafka('manufacturing_orders', {**order})

            if current_step_index < total_steps and current_step_index > 1:
                for order in data_store['manufacturing_orders']:
                    if order['orderNumber'] == order_number:
                        order['timestamp'] = datetime.now(timezone.utc).isoformat()

                        for option in workflow_data['options'][current_step_index - 1].get('actions', []):
                            if option.get('action') == button_pressed:
                                if option.get('external'):
                                    step_current_topic = option.get('topic')
                                    action_current = option.get('externalAction')
                                    send_to_kafka(step_current_topic, {'value': action_current, **order})

                                    #Demo adaptation to add second action
                                    if step_current_topic == 'ISPEScene1':
                                        if action_current == True:
                                            send_to_kafka('ISPEScene2', {'value': False, **order})
                                        elif action_current == False:   
                                            send_to_kafka('ISPEScene2', {'value': True, **order})

                                    elif step_current_topic == 'ISPEScene2':
                                        if action_current == True:
                                            send_to_kafka('ISPEScene1', {'value': False, **order})
                                        elif action_current == False:   
                                            send_to_kafka('ISPEScene1', {'value': True, **order})
                                    break

            if current_step_index == total_steps:
                for order in data_store['manufacturing_orders']:
                    if order['orderNumber'] == order_number:
                        order['status'] = 'Completed'
                        order['timestamp'] = datetime.now(timezone.utc).isoformat()

                        for actions in workflow_data['options'][current_step_index - 1].get('actions', []):
            
                            if actions.get('action') == button_pressed:
                                if actions.get('external'):
                                    topic = actions.get('topic')
                                    external_action = actions.get('externalAction')
                                    send_to_kafka(topic, {'value': external_action, **order})

                                    #Demo adaptation to add second action
                                    if topic == 'ISPEScene1':
                                        if external_action == True:
                                            send_to_kafka('ISPEScene2', {'value': False, **order})
                                        elif external_action == False:   
                                            send_to_kafka('ISPEScene2', {'value': True, **order})

                                    elif topic == 'ISPEScene2':
                                        if external_action == True:
                                            send_to_kafka('ISPEScene1', {'value': False, **order})
                                        elif external_action == False:   
                                            send_to_kafka('ISPEScene1', {'value': True, **order})
                                    break

                        send_to_kafka('manufacturing_orders', {**order})

                        # Reset all values to null for all external topics
                        for step in workflow_data['options']:
                            for action in step.get('actions'):
                                if action.get('external') == True:
                                    topic = action.get('topic')
                                    send_to_kafka(topic, {'value': False, **order})

            # Remember progress on the server so Process Instructions doesn't depend on localStorage
            for order in data_store['manufacturing_orders']:
                if order['orderNumber'] == order_number:
                    order['currentStep'] = current_step_index
                    order['lastAction'] = button_pressed
                    # completion time per step (1-based), for the dashboard step tracker
                    order.setdefault('stepTimes', {})[str(current_step_index)] = datetime.now(timezone.utc).isoformat()

            return jsonify({'success': True})

        except Exception as e:
            print(f"Error in /api/workflows: {e}")
            return jsonify({'error': 'Internal server error'}), 500
    


    #returns workflow for process instructions
    @app.route('/api/get-workflow', methods=['GET'])
    @login_required
    @permission_required('order-management', 'process-instructions')
    def get_workflow():
        orderNumber = request.args.get('orderNumber')
        print(f"Requested Order: {orderNumber}")
        order = next((order for order in data_store['manufacturing_orders'] if order['orderNumber'] == orderNumber), None)
        if not order:
            return jsonify({'error': 'Order not found'}), 404
        workflow = order.get('workflow')

    
        workflow_path = os.path.join(os.path.dirname(__file__), 'workflows', f'{workflow}.json')
        if os.path.exists(workflow_path):
            with open(workflow_path) as workflow_file:
                workflow_data = json.load(workflow_file)

            steps = workflow_data.get('options') or []
            status = order.get('status')
            if status == 'Completed':
                current_step = len(steps)
            elif status == 'Started':
                current_step = order.get('currentStep')  # None -> client falls back to localStorage
            else:
                current_step = 0

            data = {
                'workflows': steps,
                'workflow_name': workflow_data.get('workflowName'),
                'currentStep': current_step,
            }
            return jsonify(data)
        else:
            return jsonify({'error': 'Workflow not found'}), 404

    @app.route('/data-tree')
    @check_subscription("data-tree")
    @permission_required('data-tree')
    def data_tree():
        return render_template('data-tree.html')

    @app.route('/sampling')
    @check_subscription("sampling")
    @permission_required('sampling')
    def sampling():
        return render_template('sampling.html')

    @app.route('/process-instructions')
    @check_subscription("process-instructions")
    @permission_required('process-instructions')
    def processinstructions():
        return render_template('process-instructions.html' )

    @app.route('/settings')
    @login_required
    def settings():
        return render_template('settings.html')
    
    @app.route('/role-management')
    @check_subscription('role-management')
    @permission_required('role-management')
    def role_management():
        roles = Role.query.options(db.joinedload(Role.permissions)).all()
        subscribed_apps = [s.apps for s in Subscriptions.query.filter_by(subscribed=True).all()]
        return render_template('role-management.html', roles=roles, subscribed_apps=subscribed_apps)

    @app.route('/user-management')
    @check_subscription("user-management")
    @permission_required('user-management')
    def user_man():
        roles = Role.query.all()
        return render_template('user-management.html', roles=roles)

    @app.route('/user-profile')
    @login_required
    def user_profile():
        return render_template('user-profile.html')
    
    @app.route('/subscription-management')
    @login_required
    @permission_required('user-management')
    def subscription_management():
        from app_registry import KNOWN_APPS
        # Every known app gets a toggle state, also when it has no DB row yet (e.g. 'aas')
        subscription_status = {app_name: False for app_name in KNOWN_APPS}
        subscription_status.update({sub.apps: sub.subscribed for sub in Subscriptions.query.all()})
        
        return render_template(
            'subscription-management.html', 
            subscription_status=subscription_status
        )


    @app.route('/plantconfig')
    @check_subscription("plant-configuration")
    @permission_required('plant-configuration')
    def plantconfig():
        config_path = os.path.join(os.path.dirname(__file__), 'config.json')
        with open(config_path) as config_file:
            config = json.load(config_file)
        return render_template('plantconfig.html', config=config)

    @app.route('/processconfig')
    @check_subscription("process-configuration")
    @permission_required('process-configuration')
    def processconfig():
        return render_template('processconfig.html')

    @app.route('/workflow-management')
    @check_subscription("workflow-management")
    @permission_required('workflow-management')
    def workflow_management():
        return render_template('workflowmanagement.html')


    @app.route('/save-plant-config', methods=['POST'])
    @login_required
    @permission_required('plant-configuration')
    def save_plant_config():
        new_config = request.json
        config_path = os.path.join(os.path.dirname(__file__), 'config.json')

        with open(config_path) as config_file:
            old_config = json.load(config_file)

        new_config['Kafkaserver'] = Kafkaserver
        new_config['clusterid'] = clusterid

        # Keep keys the form doesn't send (AAS 'assets', 'basyx', ...)
        with open(config_path, 'w') as config_file:
            json.dump({**old_config, **new_config}, config_file, indent=4)

        global enterprise, site, area, process_cell, unit
        enterprise = new_config['enterprise']
        site = new_config['site']
        area = new_config['area']
        process_cell = new_config['process_cell']
        unit = new_config['unit']

        for field in ['enterprise', 'site', 'area', 'process_cell', 'unit']:
            if old_config.get(field) != new_config.get(field):
                log_field_change(
                    action_type='UPDATE', record_type='SETTING',
                    record_id='plant_config', field_name=field,
                    old_value=old_config.get(field), new_value=new_config.get(field),
                    change_reason='Plant configuration updated'
                )

        return jsonify({'status': 'Configuration saved successfully'})


    ###########################################################################################################################
    #ROLES EDITING
    ###########################################################################################################################


    @app.route('/get-role', methods=["POST"])
    @login_required
    @permission_required('role-management')
    def define_role():
        data = request.get_json()
        new_role = data.get('created_role')
        allowed_apps = data.get('role_apps')

        if not new_role or not allowed_apps:
            return jsonify({'message': 'Role name and at least one function required.'}), 400

        from core.roles import SUPER_USER, refuse_super_user_change
        if new_role == SUPER_USER:
            return refuse_super_user_change('redefine the Super User role')

        if isinstance(allowed_apps, dict):
            perm_keys = list(allowed_apps.keys())
        else:
            perm_keys = list(allowed_apps)

        # Capture existence BEFORE any mutations
        existing_role = Role.query.filter_by(name=new_role).first()
        is_existing = existing_role is not None

        if is_existing:
            # Capture real old permissions BEFORE deletion
            old_perm_keys = [
                row[0] for row in
                db.session.query(Permission.key)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .filter(RolePermission.role_id == existing_role.id)
                .all()
            ]
            RolePermission.query.filter_by(role_id=existing_role.id).delete()
            db.session.flush()
            role = existing_role
        else:
            old_perm_keys = []
            role = Role(name=new_role)
            db.session.add(role)
            db.session.flush()

        for key in perm_keys:
            perm = Permission.query.filter_by(key=key).first()
            if not perm:
                perm = Permission(key=key)
                db.session.add(perm)
                db.session.flush()
            rp = RolePermission(role_id=role.id, permission_id=perm.id)
            db.session.add(rp)

        db.session.commit()

        action_type = 'UPDATE' if is_existing else 'CREATE'
        log_audit(
            action_type=action_type,
            record_type='ROLE',
            record_id=str(role.id),
            change_reason=f'Role "{new_role}" {"updated" if is_existing else "created"} with permissions: {perm_keys}'
        )

        # Log field-level change for UPDATE so old vs new permissions are captured
        if is_existing:
            log_field_change(
                action_type='UPDATE',
                record_type='ROLE',
                record_id=str(role.id),
                field_name='permissions',
                old_value=str(old_perm_keys),
                new_value=str(perm_keys),
                change_reason=f'Role "{new_role}" permissions updated'
            )

        return jsonify({'message': f'Role "{new_role}" saved in database.', 'role_id': role.id, 'permissions': perm_keys})

    # E02-S5: this route used to be nested after define_role's return and never registered,
    # so the Edit button on the role management page failed.
    @app.route('/get-role/<role_name>', methods=["GET"])
    @login_required
    @permission_required('role-management')
    def get_role(role_name):
        role = Role.query.filter_by(name=role_name).first()
        if not role:
            return jsonify({'message': 'Role not found'}), 404

        permissions = [
            {'key': perm.key} for perm in
            Permission.query.join(RolePermission, Permission.id == RolePermission.permission_id)
            .filter(RolePermission.role_id == role.id).all()
        ]

        return jsonify({'name': role.name, 'permissions': permissions})


    @app.route('/update-role', methods=["POST"])
    @login_required
    @permission_required('role-management')
    def update_role():
        data = request.get_json()
        role_name = data.get('role_name')
        updated_apps = data.get('updated_role_apps')

        if not role_name or not updated_apps:
            return jsonify({'message': 'Role name and at least one function required.'}), 400

        from core.roles import SUPER_USER, refuse_super_user_change
        if role_name == SUPER_USER:
            return refuse_super_user_change('change the Super User role')

        role = Role.query.filter_by(name=role_name).first()
        if not role:
            return jsonify({'message': 'Role not found'}), 404

        if isinstance(updated_apps, dict):
            perm_keys = list(updated_apps.keys())
        else:
            perm_keys = list(updated_apps)

        # Capture real old permissions BEFORE deletion
        old_perm_keys = [
            row[0] for row in
            db.session.query(Permission.key)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .filter(RolePermission.role_id == role.id)
            .all()
        ]

        # Remove existing permissions
        RolePermission.query.filter_by(role_id=role.id).delete()
        db.session.flush()

        # Recreate permissions
        for key in perm_keys:
            perm = Permission.query.filter_by(key=key).first()
            if not perm:
                perm = Permission(key=key)
                db.session.add(perm)
                db.session.flush()
            rp = RolePermission(role_id=role.id, permission_id=perm.id)
            db.session.add(rp)

        db.session.commit()

        log_field_change(
            action_type='UPDATE',
            record_type='ROLE',
            record_id=str(role.id),
            field_name='permissions',
            old_value=str(old_perm_keys),  # ← real previous state
            new_value=str(perm_keys),
            change_reason=f'Role "{role_name}" permissions updated'
        )

        return jsonify({'message': f'Role "{role_name}" updated successfully.', 'permissions': perm_keys})


    from audit_dashboard import audit_bp
    app.register_blueprint(audit_bp)


    # Core ingest: one consumer thread per process, started here instead of by run.py.
    # No thread when Kafka is disabled (DISABLE_KAFKA=1) or the broker was unreachable at import.
    if consumer is not None:
        core_events.start_ingest(app, run_core_ingest)
    else:
        print("Kafka consumer unavailable: core ingest not started.", flush=True)

    return app