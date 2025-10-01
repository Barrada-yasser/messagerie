from pymongo import MongoClient
import certifi

try:
    uri = "mongodb+srv://barradayasser2004_db_user:%40TRPen_LNmnvk2u@cluster0.mwbtcup.mongodb.net/?retryWrites=true&w=majority&appName=Cluster0"
    
    client = MongoClient(uri, tlsCAFile=certifi.where())
    
    # Tester la connexion
    client.admin.command('ping')
    print("✅ Connexion réussie à MongoDB Atlas!")
    
    # Lister les bases de données
    print("Bases de données:", client.list_database_names())
    
except Exception as e:
    print(f"❌ Erreur: {e}")