release: python manage.py migrate
web: gunicorn honeycomb.wsgi --worker-class gthread --threads 4 --log-file -
