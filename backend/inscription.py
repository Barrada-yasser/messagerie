import boto3
import hashlib
from dotenv import load_dotenv
import os
from pymongo import MongoClient
import time
import uuid
import shutil
from pathlib import Path
from typing import Optional

from boto3.dynamodb.conditions import Attr
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Charger les variables d'environnement
load_dotenv()

# ===== CONFIGURATION AWS DYNAMODB =====
dynamodb = boto3.resource(
    'dynamodb',
    aws_access_key_id=os.getenv('AWS_ACCESS_KEY_ID'),
    aws_secret_access_key=os.getenv('AWS_SECRET_ACCESS_KEY'),
    region_name=os.getenv('AWS_REGION')
)

table_name = os.getenv('DYNAMODB_TABLE_NAME', 'Users')
table = dynamodb.Table(table_name)

# ===== CONFIGURATION MONGODB =====
mongo_client = MongoClient(os.getenv('MONGODB_URI'))
db = mongo_client[os.getenv('MONGODB_DATABASE', 'CHATAPP')]
messages_collection = db['messages']
user_info_collection = db['user_info']

# ===== GESTION DES SESSIONS EN MÉMOIRE =====
active_sessions = {}  # {session_token: user_id}

# ===== CRÉER LES DOSSIERS D'UPLOAD =====
UPLOAD_DIR = Path('uploads')
AUDIO_DIR = UPLOAD_DIR / 'audio'
IMAGE_DIR = UPLOAD_DIR / 'images'

AUDIO_DIR.mkdir(parents=True, exist_ok=True)
IMAGE_DIR.mkdir(parents=True, exist_ok=True)


# ===============================
# FONCTIONS UTILITAIRES
# ===============================

def generate_user_id(email):
    """Génère un user_id basé sur le hash de l'email"""
    return hashlib.sha256(email.lower().encode()).hexdigest()


def generate_session_token():
    """Génère un token de session unique"""
    return str(uuid.uuid4())


def add_timestamp_to_filename(filename):
    """Ajoute un timestamp au nom de fichier"""
    name, ext = os.path.splitext(filename)
    timestamp = int(time.time())
    return f"{name}_{timestamp}{ext}"


# ===============================
# GESTION DES UTILISATEURS (DYNAMODB)
# ===============================

def create_user(nom, email, password):
    """
    Crée un utilisateur dans DynamoDB et stocke son mot de passe dans MongoDB
    
    Args:
        nom (str): Nom de l'utilisateur
        email (str): Email de l'utilisateur
        password (str): Mot de passe (stocké dans MongoDB)
    
    Returns:
        dict: Résultat de l'opération
    """
    try:
        user_id = generate_user_id(email)
        
        # Vérifier si l'utilisateur existe déjà dans DynamoDB
        response = table.get_item(Key={'user_id': user_id})
        if 'Item' in response:
            return {
                'success': False,
                'message': 'Un utilisateur avec cet email existe déjà'
            }
        
        # Créer l'utilisateur dans DynamoDB (seulement nom)
        table.put_item(
            Item={
                'user_id': user_id,
                'nom': nom
            }
        )
        
        # Stocker email et mot de passe dans MongoDB
        user_info_collection.insert_one({
            'user_id': user_id,
            'email': email.lower(),
            'password': password  # Non haché selon votre demande
        })
        
        return {
            'success': True,
            'message': 'Utilisateur créé avec succès',
            'user_id': user_id
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de la création: {str(e)}'
        }


# ===============================
# GESTION DE L'AUTHENTIFICATION
# ===============================

def login(email, password):
    """
    Connecte un utilisateur et crée une session
    
    Args:
        email (str): Email de l'utilisateur
        password (str): Mot de passe
    
    Returns:
        dict: Token de session si succès
    """
    try:
        user_id = generate_user_id(email)
        
        # Vérifier les identifiants dans MongoDB
        user_info = user_info_collection.find_one({
            'user_id': user_id,
            'email': email.lower()
        })
        
        if not user_info:
            return {
                'success': False,
                'message': 'Email incorrect'
            }
        
        if user_info['password'] != password:
            return {
                'success': False,
                'message': 'Mot de passe incorrect'
            }
        
        # Créer une session
        session_token = generate_session_token()
        active_sessions[session_token] = user_id
        
        # Récupérer le nom depuis DynamoDB
        dynamo_user = table.get_item(Key={'user_id': user_id})
        nom = dynamo_user.get('Item', {}).get('nom', 'Utilisateur')
        
        return {
            'success': True,
            'message': 'Connexion réussie',
            'session_token': session_token,
            'user_id': user_id,
            'nom': nom
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de la connexion: {str(e)}'
        }


def logout(session_token):
    """
    Déconnecte un utilisateur
    
    Args:
        session_token (str): Token de session
    
    Returns:
        dict: Résultat de l'opération
    """
    if session_token in active_sessions:
        del active_sessions[session_token]
        return {
            'success': True,
            'message': 'Déconnexion réussie'
        }
    else:
        return {
            'success': False,
            'message': 'Session invalide'
        }


def get_current_user(session_token):
    """
    Récupère l'utilisateur connecté
    
    Args:
        session_token (str): Token de session
    
    Returns:
        dict: Informations de l'utilisateur ou None
    """
    if session_token not in active_sessions:
        return {
            'success': False,
            'message': 'Session invalide ou expirée'
        }
    
    user_id = active_sessions[session_token]
    
    # Récupérer le nom depuis DynamoDB
    dynamo_user = table.get_item(Key={'user_id': user_id})
    
    if 'Item' in dynamo_user:
        return {
            'success': True,
            'user_id': user_id,
            'nom': dynamo_user['Item']['nom']
        }
    else:
        return {
            'success': False,
            'message': 'Utilisateur non trouvé'
        }


# ===============================
# GESTION DES MESSAGES TEXTE
# ===============================

def send_text_message(session_token, receiver_id, message_text):
    """
    Envoie un message texte
    
    Args:
        session_token (str): Token de session de l'expéditeur
        receiver_id (str): ID du destinataire
        message_text (str): Contenu du message
    
    Returns:
        dict: Résultat de l'opération
    """
    try:
        # Vérifier la session
        current_user = get_current_user(session_token)
        if not current_user['success']:
            return current_user
        
        sender_id = current_user['user_id']
        
        # Créer le message
        message = {
            'sender_id': sender_id,
            'receiver_id': receiver_id,
            'message_text': message_text,
            'timestamp': int(time.time()),
            'type': 'text'
        }
        
        # Sauvegarder dans MongoDB
        result = messages_collection.insert_one(message)
        
        return {
            'success': True,
            'message': 'Message envoyé',
            'message_id': str(result.inserted_id)
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de l\'envoi: {str(e)}'
        }


def get_messages_between_users(session_token, other_user_id):
    """
    Récupère tous les messages entre deux utilisateurs
    
    Args:
        session_token (str): Token de session
        other_user_id (str): ID de l'autre utilisateur
    
    Returns:
        dict: Liste des messages
    """
    try:
        # Vérifier la session
        current_user = get_current_user(session_token)
        if not current_user['success']:
            return current_user
        
        user_id = current_user['user_id']
        
        # Récupérer les messages dans les deux sens
        messages = messages_collection.find({
            '$or': [
                {'sender_id': user_id, 'receiver_id': other_user_id},
                {'sender_id': other_user_id, 'receiver_id': user_id}
            ]
        }).sort('timestamp', 1)
        
        messages_list = []
        for msg in messages:
            msg['_id'] = str(msg['_id'])  # Convertir ObjectId en string
            messages_list.append(msg)
        
        return {
            'success': True,
            'count': len(messages_list),
            'messages': messages_list
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de la récupération: {str(e)}'
        }


# ===============================
# GESTION DES FICHIERS AUDIO
# ===============================

def upload_audio(session_token, receiver_id, audio_file_path):
    """
    Upload un fichier audio et envoie le message
    
    Args:
        session_token (str): Token de session
        receiver_id (str): ID du destinataire
        audio_file_path (str): Chemin du fichier audio source
    
    Returns:
        dict: Résultat de l'opération
    """
    try:
        # Vérifier la session
        current_user = get_current_user(session_token)
        if not current_user['success']:
            return current_user
        
        sender_id = current_user['user_id']
        
        # Vérifier si le fichier existe
        if not os.path.exists(audio_file_path):
            return {
                'success': False,
                'message': 'Fichier audio introuvable'
            }
        
        # Préparer le nom de fichier
        filename = os.path.basename(audio_file_path)
        destination = AUDIO_DIR / filename
        
        # Si le fichier existe déjà, ajouter un timestamp
        if destination.exists():
            filename = add_timestamp_to_filename(filename)
            destination = AUDIO_DIR / filename
        
        # Copier le fichier
        shutil.copy2(audio_file_path, destination)
        
        # Sauvegarder dans MongoDB
        message = {
            'sender_id': sender_id,
            'receiver_id': receiver_id,
            'file_path': str(destination),
            'timestamp': int(time.time()),
            'type': 'audio',
            'read': False
        }
        
        result = messages_collection.insert_one(message)
        
        return {
            'success': True,
            'message': 'Fichier audio envoyé',
            'message_id': str(result.inserted_id),
            'file_path': str(destination)
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de l\'upload: {str(e)}'
        }


# ===============================
# GESTION DES IMAGES
# ===============================

def upload_image(session_token, receiver_id, image_file_path):
    """
    Upload une image et envoie le message
    
    Args:
        session_token (str): Token de session
        receiver_id (str): ID du destinataire
        image_file_path (str): Chemin du fichier image source
    
    Returns:
        dict: Résultat de l'opération
    """
    try:
        # Vérifier la session
        current_user = get_current_user(session_token)
        if not current_user['success']:
            return current_user
        
        sender_id = current_user['user_id']
        
        # Vérifier si le fichier existe
        if not os.path.exists(image_file_path):
            return {
                'success': False,
                'message': 'Fichier image introuvable'
            }
        
        # Préparer le nom de fichier
        filename = os.path.basename(image_file_path)
        destination = IMAGE_DIR / filename
        
        # Si le fichier existe déjà, ajouter un timestamp
        if destination.exists():
            filename = add_timestamp_to_filename(filename)
            destination = IMAGE_DIR / filename
        
        # Copier le fichier
        shutil.copy2(image_file_path, destination)
        
        # Sauvegarder dans MongoDB
        message = {
            'sender_id': sender_id,
            'receiver_id': receiver_id,
            'file_path': str(destination),
            'timestamp': int(time.time()),
            'type': 'image',
            'read': False
        }
        
        result = messages_collection.insert_one(message)
        
        return {
            'success': True,
            'message': 'Image envoyée',
            'message_id': str(result.inserted_id),
            'file_path': str(destination)
        }
        
    except Exception as e:
        return {
            'success': False,
            'message': f'Erreur lors de l\'upload: {str(e)}'
        }


# ===============================
# API FASTAPI
# ===============================

app = FastAPI(title="ChatApp API", version="1.0.0")

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Servir les fichiers statiques
static_root = Path("static")
static_root.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_root)), name="static")
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


# ===============================
# Modèles Pydantic
# ===============================

class RegisterRequest(BaseModel):
    nom: str
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class SendMessageRequest(BaseModel):
    receiver_id: str
    message_text: str


# ===============================
# Dépendances / Helpers
# ===============================

def get_session_from_header(x_session_token: str = Header(alias="X-Session-Token")):
    if not x_session_token:
        raise HTTPException(status_code=401, detail="X-Session-Token manquant")
    user_info = get_current_user(x_session_token)
    if not user_info.get('success'):
        raise HTTPException(status_code=401, detail="Session invalide")
    return {"session_token": x_session_token, "user_id": user_info["user_id"], "nom": user_info["nom"]}


# ===============================
# Routes Utilisateurs
# ===============================

@app.post("/register")
def api_register(payload: RegisterRequest):
    result = create_user(payload.nom, payload.email, payload.password)
    if not result.get('success'):
        raise HTTPException(status_code=400, detail=result.get('message'))
    return result


@app.post("/login")
def api_login(payload: LoginRequest):
    result = login(payload.email, payload.password)
    if not result.get('success'):
        raise HTTPException(status_code=401, detail=result.get('message'))
    return result


@app.get("/search_user")
def api_search_user(q: str):
    """Recherche par email exact (Mongo) ou par nom (contient) dans DynamoDB."""
    q_lower = q.strip().lower()

    # 1) Chercher par email exact dans MongoDB
    user_info = user_info_collection.find_one({'email': q_lower})
    if user_info:
        user_id = user_info['user_id']
        dyn = table.get_item(Key={'user_id': user_id})
        nom = dyn.get('Item', {}).get('nom', 'Utilisateur')
        return {"success": True, "results": [{"user_id": user_id, "nom": nom, "email": user_info['email']}]}

    # 2) Chercher par nom contenant dans DynamoDB (scan)
    try:
        response = table.scan(FilterExpression=Attr("nom").contains(q))
        items = response.get('Items', [])
        results = []
        for it in items:
            ui = user_info_collection.find_one({'user_id': it['user_id']})
            results.append({
                'user_id': it['user_id'],
                'nom': it.get('nom', 'Utilisateur'),
                'email': ui['email'] if ui else None,
            })
        return {"success": True, "results": results}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur recherche: {str(e)}")


# ===============================
# Routes Messages
# ===============================

@app.post("/send_message")
def api_send_message(payload: SendMessageRequest, session=Depends(get_session_from_header)):
    result = send_text_message(session['session_token'], payload.receiver_id, payload.message_text)
    if not result.get('success'):
        raise HTTPException(status_code=400, detail=result.get('message'))
    return result


@app.post("/send_audio")
def api_send_audio(receiver_id: str = Form(...), file: UploadFile = File(...), session=Depends(get_session_from_header)):
    try:
        original_name = file.filename or "audio"
        safe_name = add_timestamp_to_filename(original_name)
        destination = AUDIO_DIR / safe_name
        with open(destination, "wb") as f:
            shutil.copyfileobj(file.file, f)

        web_path = f"/uploads/audio/${safe_name}".replace("$", "")
        message = {
            'sender_id': session['user_id'],
            'receiver_id': receiver_id,
            'file_path': web_path,
            'timestamp': int(time.time()),
            'type': 'audio',
            'read': False
        }
        result = messages_collection.insert_one(message)
        return {
            'success': True,
            'message': 'Fichier audio envoyé',
            'message_id': str(result.inserted_id),
            'file_path': web_path
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur upload audio: {str(e)}")


@app.post("/send_image")
def api_send_image(receiver_id: str = Form(...), file: UploadFile = File(...), session=Depends(get_session_from_header)):
    try:
        original_name = file.filename or "image"
        safe_name = add_timestamp_to_filename(original_name)
        destination = IMAGE_DIR / safe_name
        with open(destination, "wb") as f:
            shutil.copyfileobj(file.file, f)

        web_path = f"/uploads/images/${safe_name}".replace("$", "")
        message = {
            'sender_id': session['user_id'],
            'receiver_id': receiver_id,
            'file_path': web_path,
            'timestamp': int(time.time()),
            'type': 'image',
            'read': False
        }
        result = messages_collection.insert_one(message)
        return {
            'success': True,
            'message': 'Image envoyée',
            'message_id': str(result.inserted_id),
            'file_path': web_path
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur upload image: {str(e)}")


@app.get("/messages")
def api_get_messages(other_user_id: str, session=Depends(get_session_from_header)):
    result = get_messages_between_users(session['session_token'], other_user_id)
    # Marquer comme lus les messages reçus
    try:
        messages_collection.update_many(
            {
                'sender_id': other_user_id,
                'receiver_id': session['user_id'],
                '$or': [ {'read': {'$exists': False}}, {'read': False} ]
            },
            { '$set': { 'read': True } }
        )
    except Exception:
        pass
    if not result.get('success'):
        raise HTTPException(status_code=400, detail=result.get('message'))
    return result


@app.get("/conversations")
def api_conversations(session=Depends(get_session_from_header)):
    """Retourne la liste des conversations avec dernier message et non lus."""
    user_id = session['user_id']
    try:
        pipeline = [
            { '$match': { '$or': [ { 'sender_id': user_id }, { 'receiver_id': user_id } ] } },
            { '$addFields': {
                'peer_id': { '$cond': [ { '$eq': [ '$sender_id', user_id ] }, '$receiver_id', '$sender_id' ] }
            }},
            { '$sort': { 'timestamp': -1 } },
            { '$group': {
                '_id': '$peer_id',
                'last_message': { '$first': '$$ROOT' },
                'unread': {
                    '$sum': {
                        '$cond': [
                            {
                                '$and': [
                                    { '$eq': [ '$receiver_id', user_id ] },
                                    { '$or': [ { '$eq': [ '$read', False ] }, { '$eq': [ { '$ifNull': [ '$read', False ] }, False ] } ] }
                                ]
                            },
                            1,
                            0
                        ]
                    }
                }
            }},
            { '$sort': { 'last_message.timestamp': -1 } }
        ]
        convs = list(messages_collection.aggregate(pipeline))
        results = []
        for c in convs:
            peer_id = c['_id']
            # nom/email
            dyn = table.get_item(Key={'user_id': peer_id})
            nom = dyn.get('Item', {}).get('nom', 'Utilisateur')
            ui = user_info_collection.find_one({'user_id': peer_id})
            results.append({
                'user_id': peer_id,
                'nom': nom,
                'email': ui['email'] if ui else None,
                'last_message': {
                    'type': c['last_message'].get('type'),
                    'message_text': c['last_message'].get('message_text'),
                    'file_path': c['last_message'].get('file_path'),
                    'timestamp': c['last_message'].get('timestamp'),
                    'sender_id': c['last_message'].get('sender_id')
                },
                'unread': int(c.get('unread', 0))
            })
        return { 'success': True, 'conversations': results }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur conversations: {str(e)}")


@app.get("/")
def api_root():
    return {"status": "ok", "service": "ChatApp API"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.inscription:app", host="0.0.0.0", port=int(os.getenv('PORT', 8000)), reload=True)