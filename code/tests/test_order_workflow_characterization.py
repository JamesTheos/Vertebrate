"""
Characterization tests for the order, workflow and PLC-command routes (E01 S4).

They pin what these routes return today for a logged-in user who holds every
key S4 assigns, so adding the permission guards cannot silently change the
answers. Kafka is off; send_to_kafka and the topic lookup are patched.
"""
import json
import os
from unittest.mock import patch

import pytest

from tests._auth import login_as

S4_KEYS = ('process-instructions', 'order-management', 'workflow-overview',
           'manufacturing-orders', 'process-configuration', 'workflow-management')

WF_NAME = 'pytest_wf_char'
WF_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'workflows', f'{WF_NAME}.json')
WORKFLOW = {
    'workflowName': WF_NAME,
    'options': [
        {'actions': [{'action': 'Start', 'external': True, 'topic': 'ISPEScene1', 'externalAction': True}]},
        {'actions': [{'action': 'Next', 'external': False}]},
        {'actions': [{'action': 'Finish', 'external': False}]},
    ],
}
ORDER = 'PYTEST-CHAR-001'


@pytest.fixture
def workflow_file():
    with open(WF_PATH, 'w') as f:
        json.dump(WORKFLOW, f)
    yield WF_NAME
    if os.path.exists(WF_PATH):
        os.remove(WF_PATH)


@pytest.fixture
def released_order(workflow_file):
    import app as app_module
    order = {'orderNumber': ORDER, 'product': 'P', 'lotNumber': 'L',
             'workflow': workflow_file, 'status': 'Released'}
    app_module.data_store['manufacturing_orders'].append(order)
    yield order
    app_module.data_store['manufacturing_orders'][:] = [
        o for o in app_module.data_store['manufacturing_orders'] if o.get('orderNumber') != ORDER]


@pytest.fixture
def logged_in(app, client):
    login_as(app, client, perms=S4_KEYS)
    yield client
    client.post('/logoutUser', content_type='application/json')


class TestOrderReads:

    def test_released_orders_lists_released_and_started(self, logged_in, released_order):
        body = logged_in.get('/api/released-orders').get_json()
        assert ORDER in [o['orderNumber'] for o in body['orders']]

    def test_order_status_returns_every_order(self, logged_in, released_order):
        body = logged_in.get('/api/order-status').get_json()
        assert ORDER in [o['orderNumber'] for o in body['ordersOverview']]

    def test_get_workflow_for_released_order_starts_at_step_0(self, logged_in, released_order):
        body = logged_in.get(f'/api/get-workflow?orderNumber={ORDER}').get_json()
        assert body['workflow_name'] == WF_NAME
        assert body['currentStep'] == 0
        assert len(body['workflows']) == 3

    def test_get_workflow_unknown_order_is_404(self, logged_in):
        assert logged_in.get('/api/get-workflow?orderNumber=nope').status_code == 404


class TestWorkflowStepsPlcCommands:

    def test_missing_fields_is_400(self, logged_in):
        assert logged_in.post('/api/workflows', json={}).status_code == 400

    def test_unknown_workflow_is_404(self, logged_in):
        resp = logged_in.post('/api/workflows', json={
            'workflow_name': 'pytest_wf_missing', 'orderNumber': ORDER, 'currentStep': 1, 'action': 'Start'})
        assert resp.status_code == 404

    def test_first_step_starts_order_and_sends_plc_command(self, logged_in, released_order):
        with patch('app.send_to_kafka') as send:
            resp = logged_in.post('/api/workflows', json={
                'workflow_name': WF_NAME, 'orderNumber': ORDER, 'currentStep': 1, 'action': 'Start'})
        assert resp.get_json() == {'success': True}
        assert released_order['status'] == 'Started'
        assert released_order['currentStep'] == 1
        topics = [c.args[0] for c in send.call_args_list]
        assert topics[:2] == ['ISPEScene1', 'ISPEScene2']   # demo pairs Scene1 with Scene2
        assert topics[-1] == 'manufacturing_orders'

    def test_last_step_completes_order(self, logged_in, released_order):
        with patch('app.send_to_kafka'):
            logged_in.post('/api/workflows', json={
                'workflow_name': WF_NAME, 'orderNumber': ORDER, 'currentStep': 3, 'action': 'Finish'})
        assert released_order['status'] == 'Completed'


class TestOrderSubmissionHelpers:

    def test_released_workflows_lists_names(self, logged_in):
        body = logged_in.get('/get-released-workflows').get_json()
        assert isinstance(body['workflows'], list)

    def test_manufacturing_orders_data_post_requires_product_name(self, logged_in):
        assert logged_in.post('/manufacturing-orders-data', json={}).status_code == 400

    def test_manufacturing_orders_data_get_returns_next_order_number(self, logged_in):
        logged_in.post('/manufacturing-orders-data', json={'productName': 'pytest-product'})
        body = logged_in.get('/manufacturing-orders-data').get_json()
        assert isinstance(body['orderNumber'], int) and body['orderNumber'] >= 1


class TestWorkflowManagementReads:

    def test_get_workflows_lists_files(self, logged_in, workflow_file):
        assert WF_NAME in logged_in.get('/get-workflows').get_json()['workflows']

    def test_get_workflow_by_name(self, logged_in, workflow_file):
        body = logged_in.get(f'/get-workflow/{WF_NAME}').get_json()
        assert body['workflows']['workflowName'] == WF_NAME
        assert 'released_workflows' in body

    def test_get_workflow_by_unknown_name_is_404(self, logged_in):
        assert logged_in.get('/get-workflow/pytest_wf_missing').status_code == 404

    def test_get_all_workflows_has_name_and_state(self, logged_in):
        body = logged_in.get('/get-all-workflows').get_json()
        assert isinstance(body, list)
        assert all(set(e) == {'workflow_name', 'state'} for e in body)

    def test_get_all_topics_returns_topic_list(self, logged_in):
        with patch('consumeWorkflows.get_all_topics', return_value=['ISPEMTemp']):
            body = logged_in.get('/api/get-all-topics').get_json()
        assert body == {'topics': ['ISPEMTemp']}
