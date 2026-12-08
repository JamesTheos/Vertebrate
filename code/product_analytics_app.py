from flask_login import login_required
from utils import permission_required
from flask import Blueprint, jsonify  # Import Flask and related modules for web server and request handling
from confluent_kafka import KafkaError, Consumer, OFFSET_BEGINNING  # Import Kafka modules for consuming messages
from confluent_kafka import KafkaException
import json  # Import JSON module for data serialization
import logging  # Import logging module for logging
import threading  # Import threading module for running background tasks
from datetime import datetime  # Import datetime module for date and time handling
import os

# Load the configuration for the ISA95 model
config_path = os.path.join(os.path.dirname(__file__), 'config.json')
with open(config_path) as config_file:
        config = json.load(config_file)
    
Kafkaserver = os.environ.get('KAFKASERVER', config['Kafkaserver'])
clusterid= config['clusterid']

# DISABLE_KAFKA=1 (tests, offline runs): build no consumer and start no thread, like consumeWorkflows
_kafka_disabled = os.environ.get('DISABLE_KAFKA', '0') == '1'

orders_lock = threading.Lock()

product_analytics_app = Blueprint('product_analytics_app',__name__)  # Initialize Flask application

kafka_conf_init = {
    'bootstrap.servers': Kafkaserver,
    'group.id': 'manufacturing_orders_init',
    'auto.offset.reset': 'earliest'
}

kafka_conf_products = {
    'bootstrap.servers': Kafkaserver,
    'group.id': 'product-analysis-group-products',
    'auto.offset.reset': 'earliest'
}

kafka_conf_values = {
    'bootstrap.servers': Kafkaserver,
    'group.id': 'product-analysis-group-values',
    'auto.offset.reset': 'earliest'
}

# Configure logging to only show critical errors
logging.basicConfig(level=logging.CRITICAL)

# Kafka consumer for receiving data from 'manufacturing_orders' topic
orders_consumer = None if _kafka_disabled else Consumer(kafka_conf_products)

# Kafka consumer for receiving data from 'ISPEMTemp' topic
temp_consumer = None if _kafka_disabled else Consumer(kafka_conf_values)

# In-memory storage for products and their orders
products = {}  # Dictionary to store products
orders = {}  # Dictionary to store orders

####### main program ########
@product_analytics_app.route('/get-products', methods=['GET'])  # Define route to get the list of products
@login_required
@permission_required('product-analytics')
def get_products():
    with orders_lock:
        #print(f"\n Products in get Products: {products} \n", flush=True)  # Print message to indicate route is called
        return jsonify({'products': list(products.keys())})  # Return the list as JSON
    

@product_analytics_app.route('/get-product-trend/<product>', methods=['GET'])  # Define route to get the trend data for a specific product
@login_required
@permission_required('product-analytics')
def get_product_trend(product):
    try:
        with orders_lock:
            #print(f"\n Product in get product trend: {product} \n", flush=True)  # Print message to indicate route is called
            if product not in products:  # Check if the product exists
                return jsonify({'status': 'error', 'message': 'Product not found'}), 404  # Return error if not found

            if product not in orders or not orders[product]:  # Check if there are orders for the product
                return jsonify({'status': 'error', 'message': 'No orders found for this product'}), 404

            # Get the newest order for the product
            newest_order = max((order for order in orders[product] if order['status'] == 'Started'), key=lambda x: x['timestamp'], default=None)
            if newest_order != None:  # Check if the newest order is completed
                #print(f"\n Newest Order in get product trend: {newest_order} \n", flush=True)  # Print message to indicate newest order
                if 'data' not in newest_order:  # Check if there is data in the newest order
                    newest_order_data = []
                else:
                    # Get the timestamp of the newest order data oldest and newest
                    oldest_order_data = min(newest_order['data'], key=lambda x: datetime.fromisoformat(x['time'])) # Get the oldest data point (time) in the newest order
                    newest_order_data = [{'value': data_point['value'], 'time': (datetime.fromisoformat(data_point['time']) - datetime.fromisoformat(oldest_order_data['time'])).total_seconds() / 60} for data_point in newest_order['data']]
                                                                                 #current time - oldest time
                    #print(f"Prodcut Analytics:\nNewest Order Time: {newest_order_data}\n", flush=True)  # Print message to indicate newest order
            else:
                newest_order_data = []

            average_data = []
            # Calculate the average values for the product
            all_data = [order['data'] for order in orders[product] if ('data' in order and order['status'] == 'Completed')]
            #print(f"Prodcut Analytics:\nAll Data: {all_data}\n", flush=True)  # Print message to indicate all data
            
            if all_data:
                # Find the maximum length of data points in all orders
                max_length = max(len(data) for data in all_data)

                # Initialize lists to store sum of values and count of values for each time point
                sum_values = [0] * max_length
                count_values = [0] * max_length
                time_diff = [0] * max_length
            
                # Sum up the values and count the occurrences for each time point
                for data in all_data:
                    oldest_order_data_avg = min(data, key=lambda x: datetime.fromisoformat(x['time']))
                    for i, data_point in enumerate(data):
                        if len(data) == max_length:
                            time_diff[i] = (datetime.fromisoformat(data_point['time']) - datetime.fromisoformat(oldest_order_data_avg['time'])).total_seconds() / 60
                        sum_values[i] += data_point['value']
                        count_values[i] += 1

                #Calculate the average values for each time point
                average_data = [{'time': time_diff[i], 'value': sum_values[i] / count_values[i]} for i in range(max_length)]
                #print(f"Prodcut Analytics:\nAverage Data: {average_data}\n", flush=True)  # Print message to indicate average data
           
        return jsonify({'newestOrder': newest_order_data, 'average': average_data})  # Return the trend data as JSON
    except Exception as e:
        logging.error(f"Error fetching product trend: {e}")  # Log any errors
        return jsonify({'status': 'error', 'message': str(e)}), 500  # Return error response
    
def consume_orders():
    print("Prodcut Analytics:Starting consume_orders thread", flush=True)  # Print message to indicate thread start
    # Define the number of messages to retrieve in one call
    num_messages = 10
    def temp_on_assign(consumer, partitions):
        for partition in partitions:
            partition.offset = OFFSET_BEGINNING
        consumer.assign(partitions)
    orders_consumer.subscribe(['manufacturing_orders'], on_assign=temp_on_assign)
    
    try:
      while True:
        msgs = orders_consumer.consume(num_messages, timeout=2.0)  # consume messages from the 'manufacturing_orders' topic
        if msgs is None:
                continue  # Continue if no message is received
        for msg in msgs:
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    continue  # Continue if end of partition is reached
                else:
                    logging.error(f"Prodcut Analytics:Consumer error: {msg.error()}")  # Log any other errors
                    continue
            order = json.loads(msg.value().decode('utf-8'))  # Deserialize the message value
            #print(f"Prodcut Analytics:Received order: {order}", flush=True)  # Print message to indicate order received
            product = order['product']  # Get the product name from the order
            orderNumber = order['orderNumber']  # Get the order ID from the order
            with orders_lock:
                if product not in products:
                    products[product] = []  # Initialize product list if not already present
                if product not in orders: #Add to Order if not present
                    orders[product] = []  # Initialize order list if not already present
                    orders[product].append(order)  # Add the order to the order list
                if not any(ord['orderNumber'] == orderNumber for ord in orders[product]): #add other order numbers to the orders array
                    orders[product].append(order)
                for ord in orders[product]:
                    if ord['orderNumber'] == orderNumber and ord['status'] != order['status']:  #update the status of the order
                        ord['status'] = order['status']
                        ord['timestamp'] = order['timestamp']
                #print(f"Prodcut Analytics:\n\nOrders in Consume Orders: {orders}\n\n", flush=True)  # Print message to indicate orders list
    except KafkaException as e:
        print("KafkaException in PAA:consume_orders:", e, flush=True)
        pass
    except Exception as e:
        print("Exception in PAA:consume_orders:", e, flush=True)
        pass
    finally:
        orders_consumer.close()

def consume_temp():
    print("Prodcut Analytics:Starting consume_temp thread", flush=True)  # Print message to indicate thread start
    # Define the number of messages to retrieve in one call
    num_messages = 100
    def temp_on_assign(consumer, partitions):
        for partition in partitions:
            partition.offset = OFFSET_BEGINNING
        consumer.assign(partitions)
    temp_consumer.subscribe(['ISPEMTemp'], on_assign=temp_on_assign)

    try:
      while True:
        msgs = temp_consumer.consume(num_messages, timeout=2.0)  # consume messages from the 'ISPEMTemp' topic
        if msgs is None:
                continue  # Continue if no message is received
        for msg in msgs:
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    continue  # Continue if end of partition is reached
                else:
                    logging.error(f"Prodcut Analytics:Consumer error: {msg.error()}")  # Log any other errors
                    continue
            temp_data = json.loads(msg.value().decode('utf-8'))  # Deserialize the message value
            #print(f" Prod. Analytics: Received temperature data", flush=True)  # Print message to indicate temperature data received

            order_id = temp_data['orderNumber']  # Get the order number from the temperature data
            product = temp_data['product']  # Get the product name from the temperature data
            #print(f"Prodcut Analytics:Product Consume Temp: {product}", flush=True)  # Print message to indicate product name
            #print(f"Prodcut Analytics:Orders Consume Temp: {orders}", flush=True)  # Print message to indicate order ID
            with orders_lock:
                if product in orders:
                   # print("Prodcut Analytics:Product in Orders")
                    for order in orders[product]:
                        if order['orderNumber'] == order_id:
                            if 'data' not in order: 
                                order['data'] = []  # Initialize data list if not already present
                            order['data'].append({'time': temp_data['timestamp'], 'value': temp_data['value']})  # Add the temperature data to the order
                            #print(f"Prodcut Analytics:Updated order data: {order['data']}", flush=True)
    except KafkaException as e:
        print("KafkaException in PAA:consume_temp", e, flush=True)
        pass
    except Exception as e:
        print("Exception in PAA:consume_temp", e, flush=True)
        pass
    finally:
        temp_consumer.close()


if not _kafka_disabled:
    threading.Thread(target=consume_orders, daemon=True).start()  # Start the consume_orders thread
    threading.Thread(target=consume_temp, daemon=True).start()  # Start the consume_temp thread
