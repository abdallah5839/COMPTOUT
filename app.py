import os
import json
import base64
import bisect
from flask import Flask, render_template, request, jsonify
from dotenv import load_dotenv
from openai import OpenAI

# Charger les variables d'environnement
load_dotenv()

app = Flask(__name__)

# Prompt pour l'extraction OCR - MÉTHODE SOLDE PROGRESSIF
OCR_PROMPT = """Tu es un expert-comptable certifié. Analyse ce relevé bancaire avec EXTRÊME PRÉCISION.

🚨 MÉTHODE OBLIGATOIRE - SOLDE PROGRESSIF:
Le montant sera calculé automatiquement par: Solde actuel - Solde précédent
Tu dois UNIQUEMENT extraire les SOLDES PROGRESSIFS (colonne de droite).

📋 Pour CHAQUE ligne du relevé, extrait:
1. DATE: format exact JJ/MM/AA (ex: 04/08/25)
2. NUMÉRO DE PIÈCE: 2 lettres + 7 chiffres (ex: CT0267711)
   - Lettres courantes: CT, VT, CH, OP, TR, CB
3. SOLDE PROGRESSIF: le nombre tout à droite de la ligne
   - C'est le solde du compte APRÈS cette opération
   - Lis TRÈS ATTENTIVEMENT chaque chiffre
   - Vérifie TROIS FOIS ce nombre

⚠️ ATTENTION CRITIQUE:
- Les montants sont en FCFA (peuvent atteindre des millions)
- Le SOLDE PROGRESSIF est la colonne la plus à DROITE
- Ne confonds PAS avec le montant débit/crédit au milieu
- Inclus TOUTES les lignes (débits ET crédits)

✅ VÉRIFICATION:
- Les soldes progressifs doivent être CROISSANTS pour les débits
- Les soldes progressifs doivent être DÉCROISSANTS pour les crédits/avoirs
- Vérifie la cohérence: le solde change à chaque ligne

Format JSON STRICT:
[
  {"date":"04/08/25","numero_piece":"CT0267711","solde_progressif":115455},
  {"date":"26/08/25","numero_piece":"CB0001234","solde_progressif":952998}
]

UNIQUEMENT du JSON valide. Aucun texte avant ou après.
Si aucune ligne trouvée: []"""


import re

def get_openai_client():
    """Crée un client OpenAI avec la clé de l'environnement."""
    key = os.getenv('OPENAI_API_KEY')
    if not key:
        raise ValueError("Clé API OpenAI non configurée sur le serveur")
    return OpenAI(api_key=key)


def validate_numero_piece(numero):
    """Valide le format du numéro de pièce (2 lettres + 7 chiffres)."""
    if not numero or numero == '-' or numero.lower() == 'illisible':
        return False, "manquant"
    pattern = r'^[A-Z]{2}\d{7}$'
    if re.match(pattern, numero.upper()):
        return True, None
    return False, f"format invalide (attendu: XX0000000)"


def validate_date(date_str):
    """Valide le format de la date (JJ/MM/AA)."""
    if not date_str:
        return False, "manquante"
    pattern = r'^(\d{2})/(\d{2})/(\d{2})$'
    match = re.match(pattern, date_str)
    if not match:
        return False, "format invalide (attendu: JJ/MM/AA)"
    jour, mois, annee = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if jour < 1 or jour > 31:
        return False, f"jour invalide ({jour})"
    if mois < 1 or mois > 12:
        return False, f"mois invalide ({mois})"
    return True, None


def validate_montant(montant):
    """Valide que le montant est un entier positif."""
    if montant is None:
        return False, "manquant"
    try:
        val = int(montant)
        if val <= 0:
            return False, "doit être positif"
        if val > 1000000000:  # Plus d'un milliard FCFA
            return False, "anormalement élevé"
        return True, None
    except (ValueError, TypeError):
        return False, "non numérique"


def validate_transaction(transaction):
    """Valide une transaction complète et retourne les alertes."""
    alerts = []

    # Valider date
    date_valid, date_error = validate_date(transaction.get('date', ''))
    if not date_valid:
        alerts.append(f"Date: {date_error}")

    # Valider numéro de pièce
    piece_valid, piece_error = validate_numero_piece(transaction.get('numero_piece', ''))
    if not piece_valid:
        alerts.append(f"N° pièce: {piece_error}")

    # Valider montant (peut être négatif pour les avoirs)
    montant = transaction.get('montant')
    if montant is None or montant == 0:
        montant_valid = False
        alerts.append("Montant: invalide ou nul")
    else:
        montant_valid = True

    return {
        'is_valid': len(alerts) == 0,
        'alerts': alerts,
        'date_valid': date_valid,
        'piece_valid': piece_valid,
        'montant_valid': montant_valid
    }


def calculate_amounts_from_balances(transactions):
    """
    Calcule les montants à partir des soldes progressifs.
    Montant = Solde actuel - Solde précédent
    Si positif = débit, si négatif = avoir (crédit)
    """
    if not transactions:
        return []

    result = []
    previous_balance = 0  # Solde initial avant la première transaction

    for i, t in enumerate(transactions):
        solde = t.get('solde_progressif', 0)

        if i == 0:
            # Première ligne: le montant est le solde lui-même
            # (ou on peut considérer que c'est la différence avec 0)
            montant = solde
        else:
            # Montant = différence avec le solde précédent
            montant = solde - previous_balance

        # Déterminer le type
        if montant > 0:
            tx_type = 'debit'
        elif montant < 0:
            tx_type = 'avoir'
            montant = abs(montant)  # Stocker en valeur absolue, le type indique le signe
        else:
            tx_type = 'nul'

        result.append({
            'date': t.get('date', ''),
            'numero_piece': t.get('numero_piece', '-'),
            'solde_progressif': solde,
            'montant': montant,
            'type': tx_type
        })

        previous_balance = solde

    return result


def find_matching_invoices(transactions, target_amount):
    """
    Trouve la combinaison de factures dont la somme est la plus proche
    du montant cible. Utilise l'algorithme meet-in-the-middle pour
    gérer efficacement jusqu'à ~40 transactions.

    Retourne toujours la meilleure correspondance trouvée, avec
    l'écart par rapport au montant cible.
    """
    montants = [t['montant'] for t in transactions]
    n = len(montants)

    if n == 0:
        return [{**t, 'paid': False} for t in transactions], [], 0

    # --- Meet-in-the-middle ---
    # Séparer en deux moitiés
    mid = n // 2
    left_count = mid
    right_count = n - mid

    # Énumérer tous les sous-ensembles de la moitié gauche
    # Stocker: {somme: ensemble d'indices}
    # Pour chaque somme, on ne garde qu'un seul ensemble d'indices
    left_map = {}
    for mask in range(1 << left_count):
        total = 0
        indices = []
        for bit in range(left_count):
            if mask & (1 << bit):
                total += montants[bit]
                indices.append(bit)
        # Ne garder qu'un seul ensemble par somme (le premier trouvé suffit)
        if total not in left_map:
            left_map[total] = indices

    # Trier les sommes gauches pour la recherche binaire
    left_sums = sorted(left_map.keys())

    best_diff = float('inf')
    best_left_indices = []
    best_right_indices = []

    # Pour chaque sous-ensemble de la moitié droite,
    # chercher le complément optimal dans la moitié gauche
    for mask in range(1 << right_count):
        right_total = 0
        right_indices = []
        for bit in range(right_count):
            if mask & (1 << bit):
                right_total += montants[mid + bit]
                right_indices.append(mid + bit)

        need = target_amount - right_total

        # Recherche binaire du complément le plus proche
        pos = bisect.bisect_left(left_sums, need)

        # Vérifier pos-1 et pos (les deux candidats les plus proches)
        for p in [pos - 1, pos]:
            if 0 <= p < len(left_sums):
                combined_sum = right_total + left_sums[p]
                diff = abs(combined_sum - target_amount)
                total_count = len(right_indices) + len(left_map[left_sums[p]])

                # Meilleure correspondance ? (ignorer le sous-ensemble vide)
                if diff < best_diff and total_count > 0:
                    best_diff = diff
                    best_left_indices = left_map[left_sums[p]]
                    best_right_indices = right_indices

                    # Match exact trouvé, on peut arrêter
                    if diff == 0:
                        break
        if best_diff == 0:
            break

    # Construire le résultat
    # Tolérance: accepter si l'écart < 1% du montant cible ou < 5000 FCFA
    max_tolerance = max(abs(target_amount) * 0.01, 5000)

    if best_diff > max_tolerance:
        # Aucune correspondance raisonnable
        return [{**t, 'paid': False} for t in transactions], [], best_diff

    paid_set = set(best_left_indices) | set(best_right_indices)
    result = []
    paid_list = []
    for i, t in enumerate(transactions):
        is_paid = i in paid_set
        result.append({**t, 'paid': is_paid})
        if is_paid:
            paid_list.append(i)

    return result, paid_list, best_diff


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/extract-ocr', methods=['POST'])
def extract_ocr():
    """Extrait les transactions d'une image via OpenAI Vision."""
    try:
        data = request.get_json()

        if not data:
            return jsonify({'error': 'Données manquantes'}), 400

        image_data = data.get('image')

        if not image_data:
            return jsonify({'error': 'Image manquante'}), 400

        # Créer le client OpenAI (clé stockée côté serveur uniquement)
        try:
            client = get_openai_client()
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        # Appeler l'API OpenAI Vision avec précision maximale
        response = client.chat.completions.create(
            model="gpt-4o",  # Meilleur modèle vision disponible
            temperature=0,   # Résultats déterministes, pas de créativité
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": OCR_PROMPT
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": image_data,
                                "detail": "high"  # Haute résolution pour meilleure lecture
                            }
                        }
                    ]
                }
            ],
            max_tokens=4096
        )

        # Extraire la réponse
        content = response.choices[0].message.content

        # Parser le JSON
        try:
            # Nettoyer la réponse (enlever les backticks si présents)
            content = content.strip()
            if content.startswith('```json'):
                content = content[7:]
            if content.startswith('```'):
                content = content[3:]
            if content.endswith('```'):
                content = content[:-3]
            content = content.strip()

            raw_transactions = json.loads(content)

            # Normaliser les soldes progressifs
            normalized_raw = []
            for t in raw_transactions:
                normalized_raw.append({
                    'date': str(t.get('date', '')).strip(),
                    'numero_piece': str(t.get('numero_piece', '-')).strip().upper(),
                    'solde_progressif': int(t.get('solde_progressif', 0)) if t.get('solde_progressif') else 0
                })

            # Calculer les montants à partir des soldes progressifs
            calculated_transactions = calculate_amounts_from_balances(normalized_raw)

            # Valider chaque transaction
            validated_transactions = []
            total_alerts = 0

            for t in calculated_transactions:
                validation = validate_transaction(t)
                t['validation'] = validation

                if not validation['is_valid']:
                    total_alerts += len(validation['alerts'])

                validated_transactions.append(t)

            # Compter débits et avoirs
            debits_count = sum(1 for t in validated_transactions if t['type'] == 'debit')
            avoirs_count = sum(1 for t in validated_transactions if t['type'] == 'avoir')

            return jsonify({
                'success': True,
                'transactions': validated_transactions,
                'total_alerts': total_alerts,
                'debits_count': debits_count,
                'avoirs_count': avoirs_count,
                'raw_response': response.choices[0].message.content
            })

        except json.JSONDecodeError as e:
            return jsonify({
                'error': 'Format de réponse invalide de l\'API',
                'raw_response': content,
                'parse_error': str(e)
            }), 400

    except Exception as e:
        error_message = str(e)
        if 'invalid_api_key' in error_message.lower() or 'incorrect api key' in error_message.lower():
            return jsonify({'error': 'Clé API OpenAI invalide'}), 401
        elif 'rate_limit' in error_message.lower():
            return jsonify({'error': 'Limite de requêtes API atteinte. Réessayez plus tard.'}), 429
        elif 'insufficient_quota' in error_message.lower():
            return jsonify({'error': 'Quota API insuffisant. Vérifiez votre abonnement OpenAI.'}), 402
        else:
            return jsonify({'error': f'Erreur API: {error_message}'}), 500


@app.route('/check-api-key', methods=['GET'])
def check_api_key():
    """Vérifie si une clé API est configurée côté serveur."""
    api_key = os.getenv('OPENAI_API_KEY')

    if api_key and api_key.startswith('sk-'):
        return jsonify({
            'configured': True,
            'message': 'Clé API configurée sur le serveur'
        })

    return jsonify({
        'configured': False,
        'message': 'Clé API non configurée sur le serveur'
    })


@app.route('/analyze', methods=['POST'])
def analyze():
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Donnees manquantes'}), 400

    transactions = data.get('transactions', [])
    paid_amount = data.get('paid_amount')

    if not transactions:
        return jsonify({'error': 'Aucune transaction a analyser'}), 400

    if paid_amount is None:
        return jsonify({'error': 'Montant paye non specifie'}), 400

    try:
        paid_amount = int(float(paid_amount))
    except (ValueError, TypeError):
        return jsonify({'error': 'Montant invalide'}), 400

    result, paid_indices, ecart = find_matching_invoices(transactions, paid_amount)

    total_paid = sum(t['montant'] for t in result if t['paid'])
    total_unpaid = sum(t['montant'] for t in result if not t['paid'])

    return jsonify({
        'success': True,
        'transactions': result,
        'summary': {
            'total_paid': round(total_paid, 0),
            'total_unpaid': round(total_unpaid, 0),
            'paid_count': len(paid_indices),
            'unpaid_count': len(result) - len(paid_indices),
            'ecart': round(ecart, 0)
        }
    })


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_ENV') != 'production'
    app.run(debug=debug, host='0.0.0.0', port=port)
