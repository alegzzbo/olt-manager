from app import create_app, socketio

# create_app() уже вызывает socketio.init_app с cors из OLT_CORS_ORIGINS
app = create_app()
