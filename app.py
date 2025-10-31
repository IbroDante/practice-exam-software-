import os
import logging
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, get_flashed_messages, Response, make_response
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
# from flask_restful import Api, Resource
from models import db, User, PracticeSession
from flask_migrate import Migrate
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
import csv
from flask_caching import Cache
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import random
from flask_socketio import SocketIO, join_room, leave_room, emit
# from flask_session import Session
from sqlalchemy.pool import QueuePool
import prometheus_client
# from prometheus_flask_exporter import PrometheusMetrics
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from io import StringIO
from redis import Redis
import time
from celery import Celery
import threading
# from docx import Document
import zipfile
import re

load_dotenv()

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    # 'poolclass': QueuePool,
    'pool_size': 100,
    'max_overflow': 50,
    'pool_timeout': 10,
    'pool_recycle': 300
}
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'secret-key')
app.config['SESSION_TYPE'] = 'redis'
app.config['SESSION_PERMANENT'] = True  # Sessions persist until explicitly cleared
app.config['SESSION_USE_SIGNER'] = True  # Sign session cookies for security
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)  # Sessions last 24 hours unless logged out
app.config['SESSION_REDIS'] = Redis(host='localhost', port=6379, db=1)
app.config['CACHE_TYPE'] = 'redis'
app.config['CACHE_REDIS_URL'] = 'redis://localhost:6379/0'
app.config['CELERY_BROKER_URL'] = 'redis://localhost:6379/2'
app.config['CELERY_RESULT_BACKEND'] = 'redis://localhost:6379/2'

# Initialize extensions
db.init_app(app)
cache = Cache(app)
celery = Celery(app.name, broker=app.config['CELERY_BROKER_URL'])
celery.conf.update(app.config)
# api = Api(app)
migrate = Migrate(app, db)
socketio = SocketIO(app, 
    cors_allowed_origins="*", 
    engineio_logger=True,  # Reduce verbose logging from EngineIO
    async_mode='eventlet',  # Explicitly use eventlet (should already be the case)
    ping_timeout=10,        # Increase timeout to 10 seconds
    ping_interval=5,        # Check client connectivity every 5 seconds
    manage_session=True, 
    logger=True,
    # async_mode='gevent'
)
# socketio = SocketIO(app, cors_allowed_origins="*", logger=True, engineio_logger=True, async_mode='gevent')

# metrics = PrometheusMetrics(app)
# Session(app)  
app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {
    '/metrics': prometheus_client.make_wsgi_app()
})

# Logging setup
logging.basicConfig(filename='logs/local.log', level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

# Flask-Login setup
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'user_login'

# Heartbeat function to broadcast server status
def heartbeat():
    while True:
        # Use Flask-SocketIO's emit with namespace and broadcast=True correctly
        socketio.emit('heartbeat', {'status': 'alive'}, namespace='/')
        logger.info("Sent heartbeat to all clients")
        time.sleep(10)  # Send every 10 seconds

# Optional: Graceful shutdown handling
@socketio.on_error_default
def default_error_handler(e):
    logger.error(f"SocketIO error: {str(e)}")

# cache = Cache(app, config={'CACHE_TYPE': 'simple'})

socketio.start_background_task(heartbeat)

# Add this after cache initialization
try:
    cache.set('test_key', 'test_value', timeout=60)
    logger.info(f"Redis test: {cache.get('test_key')}")
except Exception as e:
    logger.error(f"Redis connection failed: {str(e)}")

class UserLogin(UserMixin, User):
    def get_id(self):
        return str(self.id)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# Remove Central Server-related routes and code
# Simplify registration to allow self-registration
@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username')
        if User.query.filter_by(username=username).first():
            flash('Username already exists', 'danger')
        else:
            user = User(username=username)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            return redirect(url_for('home'))
    return render_template('register.html')

# Modified play route for self-starting exams
@app.route('/practice', methods=['GET', 'POST'])
@login_required
def practice_exam():
    if request.method == 'POST':
        # Handle exam configuration
        category = request.form.get('category')
        num_questions = int(request.form.get('num_questions', 20))
        duration = int(request.form.get('duration', 30))  # minutes
        
        # Start new practice session
        session['practice_config'] = {
            'category': category,
            'num_questions': num_questions,
            'duration': duration,
            'start_time': datetime.utcnow().isoformat(),
            'questions': [q.id for q in get_random_questions(category, num_questions)],
            'current_question': 0,
            'answers': {}
        }
        return redirect(url_for('practice_question'))
    
    # Get available categories for selection
    categories = get_categories()
    return render_template('practice_config.html', categories=categories)

@app.route('/practice/question', methods=['GET', 'POST'])
@login_required
def practice_question():
    config = session.get('practice_config')
    if not config:
        return redirect(url_for('practice_exam'))
    
    current_idx = config['current_question']
    question_id = config['questions'][current_idx]
    question = Question.query.get(question_id)
    
    if request.method == 'POST':
        # Save answer and move to next question
        config['answers'][question_id] = request.form.get('answer')
        config['current_question'] += 1
        session['practice_config'] = config
        
        if config['current_question'] >= len(config['questions']):
            return redirect(url_for('practice_results'))
    
    # Calculate remaining time
    elapsed = datetime.utcnow() - datetime.fromisoformat(config['start_time'])
    remaining = timedelta(minutes=config['duration']) - elapsed
    if remaining.total_seconds() <= 0:
        return redirect(url_for('practice_results'))
    
    return render_template('practice_question.html',
                         question=question,
                         current=current_idx+1,
                         total=len(config['questions']),
                         remaining=remaining)

@app.route('/practice/results')
@login_required
def practice_results():
    config = session.pop('practice_config', None)
    if not config:
        return redirect(url_for('practice_exam'))
    
    # Calculate score
    score = 0
    results = []
    for qid in config['questions']:
        question = Question.query.get(qid)
        user_answer = config['answers'].get(qid)
        correct = user_answer == question.correct_answer
        if correct:
            score += 1
        results.append({
            'question': question,
            'user_answer': user_answer,
            'correct': correct
        })
    
    # Update user stats
    user = current_user
    user.practice_attempts += 1
    if score > user.best_score:
        user.best_score = score
    db.session.commit()
    
    return render_template('practice_results.html',
                         score=score,
                         total=len(config['questions']),
                         results=results,
                         duration=config['duration'])

# Admin routes simplified for question management
@app.route('/admin/questions', methods=['GET', 'POST'])
@login_required
def manage_questions():
    if request.method == 'POST':
        # Handle question upload (same as previous upload_questions route)
        # ...
        pass
    questions = Question.query.all()
    return render_template('manage_questions.html', questions=questions)

# Remove all exam state management routes
# Simplify home page
@app.route('/')
def home():
    if current_user.is_authenticated:
        return render_template('home.html',
                             attempts=current_user.practice_attempts,
                             best_score=current_user.best_score)
    return render_template('landing.html')

# Simplify authentication (remove IP checks)
@app.route('/login', methods=['GET', 'POST'])
def login():
    # Simple login with username only for practice
    if request.method == 'POST':
        username = request.form.get('username')
        user = User.query.filter_by(username=username).first()
        if user:
            login_user(user)
            return redirect(url_for('home'))
        flash('Invalid username', 'danger')
    return render_template('login.html')

# Remove complex session management
@app.before_request
def simple_session_check():
    if not current_user.is_authenticated and request.endpoint not in ['login', 'register', 'static']:
        return redirect(url_for('login'))

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(host='0.0.0.0', port=5000)