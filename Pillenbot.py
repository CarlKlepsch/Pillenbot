import serial
import mysql.connector
from mysql.connector import errorcode
import time
import json
from datetime import date
from decimal import Decimal



# Serielle Schnittstelle des Arduinos (Unter Linux oft /dev/ttyACM0 oder /dev/ttyUSB0)
SERIAL_PORT = '/dev/ttyACM0'  
BAUDRATE = 9600

# MySQL Datenbank-Zugangsdaten
DB_CONFIG = {
    'user': 'meine_app_user',
    'password': 'starkes_passwort',
    'host': 'localhost',
    'database': 'Pillenspender'
}

# Zeitzone für MySQL-Sitzung (WICHTIG für WEEKDAY(CURDATE()))
# Stellen Sie sicher, dass dies mit der Zeitzone Ihres Raspberry Pi übereinstimmt!
TIMEZONE_CONFIG = '+01:00' 

# --- HILFSFUNKTIONEN ---

def send_weekday(ser):
    weekday_map = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
    today_index = datetime.today().weekday()  # Montag = 0
    weekday_code = weekday_map[today_index]
    command = f"WEEKDAY:{weekday_code}\n"
    ser.write(command.encode('utf-8'))
    print(f"[SEND] Wochentag gesendet: {command.strip()}")

def get_db_connection():
    """Stellt eine Verbindung zur MySQL-Datenbank her."""
    try:
        db = mysql.connector.connect(**DB_CONFIG)
        cursor = db.cursor()
        
        # WICHTIGE KORREKTUR: Zeitzone der MySQL-Sitzung setzen
        cursor.execute(f"SET time_zone = '{TIMEZONE_CONFIG}'")
        print(f"[DB] Timezone fuer Sitzung auf '{TIMEZONE_CONFIG}' gesetzt.")
        
        return db, cursor
    except mysql.connector.Error as err:
        if err.errno == errorcode.ER_ACCESS_DENIED_ERROR:
            print("[DB-FEHLER] Falscher Benutzername oder Passwort.")
        elif err.errno == errorcode.ER_BAD_DB_ERROR:
            print("[DB-FEHLER] Datenbank existiert nicht.")
        else:
            print(f"[DB-FEHLER] {err}")
        return None, None

def log_device_event(cursor, event_type, payload=None):
    """Protokolliert ein Ereignis in der device_event Tabelle."""
    try:
        payload_json = json.dumps(payload, default=str) if payload else None
        
        if payload_json:
            query = "INSERT INTO device_event (event_type, payload) VALUES (%s, %s)"
            cursor.execute(query, (event_type, payload_json))
        else:
            query = "INSERT INTO device_event (event_type) VALUES (%s)"
            cursor.execute(query, (event_type,))
        
    except mysql.connector.Error as err:
        print(f"[DB-FEHLER] Fehler beim Protokollieren des Events: {err}")
        # Wir lassen die Transaktion nicht fehlschlagen, wenn das Logging fehlschlägt

def execute_dispense_transaction(cursor, pill_id, dose):
    """
    Führt die Bestandsprüfung, Reduzierung und Protokollierung für eine einzelne Pille 
    in einer atomaren Transaktion durch.
    """
    try:
        # 1. Start der Transaktion und Sperren der Zeile (FOR UPDATE)
        cursor.execute("START TRANSACTION")
        
        # 2. Aktuellen Bestand abrufen und Zeile sperren
        cursor.execute("SELECT quantity FROM stock WHERE pill_id = %s FOR UPDATE", (pill_id,))
        result = cursor.fetchone()
        
        if not result:
            print(f"[DB ERROR] Pille ID {pill_id} nicht in stock Tabelle gefunden.")
            return False

        current_stock = result[0]

        if current_stock >= dose:
            # 3. Bestand aktualisieren
            new_stock = current_stock - dose
            cursor.execute("UPDATE stock SET quantity = %s WHERE pill_id = %s", (new_stock, pill_id))
            
            # 4. Ausgabe protokollieren
            # ON DUPLICATE KEY UPDATE: Wenn heute schon protokolliert wurde, Dosis aktualisieren (falls Pi neu startet)
            cursor.execute("""
                INSERT INTO dispense_log (pill_id, dispense_date, dose, success)
                VALUES (%s, CURDATE(), %s, 0)
                ON DUPLICATE KEY UPDATE dose=VALUES(dose);
            """, (pill_id, dose))
            
            # 5. Transaktion abschließen
            cursor.execute("COMMIT")
            print(f"[DB SUCCESS] Pille ID {pill_id}: {dose} Stk. ausgegeben. Neuer Bestand: {new_stock}")
            return True
        else:
            # 6. Fehler: Zu wenig Bestand
            payload = {'reason': 'LOW_STOCK', 'pill_id': pill_id, 'need': dose, 'have': current_stock}
            log_device_event(cursor, 'ERROR', payload)
            cursor.execute("ROLLBACK")
            print(f"[DB ERROR] LOW STOCK: Pille ID {pill_id}. Benötigt: {dose}, Bestand: {current_stock}")
            return False

    except mysql.connector.Error as err:
        print(f"[DB-FEHLER] Transaktionsfehler für Pille ID {pill_id}: {err}")
        cursor.execute("ROLLBACK")
        return False

# --- HAUPT-LOGIK ---

def dispense_pills():
    db, cursor = get_db_connection()
    if not db:
        return ""

    try:
        query = """
            SELECT p.id, p.servo_channel, ws.dose
            FROM pill p
            JOIN weekly_schedule ws ON ws.pill_id = p.id 
                AND ws.weekday = WEEKDAY(CURDATE())
            WHERE ws.dose > 0
            ORDER BY p.servo_channel
        """
        cursor.execute(query)
        pills_to_dispense = cursor.fetchall()

        if not pills_to_dispense:
            print("[DB INFO] Heute keine Ausgabe geplant oder Plan leer.")
            return ""

        # Annahme: max. 8 Servos (Index 0-7). Anpassen bei Bedarf.
        dispense_array = ['0'] * 8

        for pill_id, servo_channel, dose in pills_to_dispense:
            success = execute_dispense_transaction(cursor, pill_id, dose)
            if success:
                dispense_array[servo_channel] = str(dose)
            else:
                dispense_array[servo_channel] = '0'

        dispense_string = "PILLS:" + ''.join(dispense_array)

        print(f"[SERIELL SEND] Sende Befehl zum Arduino: {dispense_string}")
        return dispense_string

    except mysql.connector.Error as err:
        print(f"[DB-FEHLER] Fehler bei der Hauptabfrage: {err}")
        return ""
    finally:
        if db and db.is_connected():
            cursor.close()
            db.close()



def serial_gateway():
    """Wartet auf DISPENSE_REQUEST vom Arduino und initiiert die DB-Pruefung."""
    ser = None
    try:
        ser = serial.Serial(SERIAL_PORT, BAUDRATE, timeout=1)
        ser.flush()
        print(f"[SERIELL] Serielle Schnittstelle {SERIAL_PORT} mit Baudrate {BAUDRATE} geoeffnet.")
        print("[SERIELL] Warte auf 'DISPENSE_REQUEST' vom Arduino. Taster druecken...")
        
        while True:
            if ser.in_waiting > 0:
                line = ser.readline().decode('utf-8').strip()
                
                if line == "DISPENSE_REQUEST":
                    print("\n" + "="*40)
                    print(f"[{time.strftime('%H:%M:%S')}] [SERIELL] Ausgabeanfrage vom Arduino erhalten. Pruefe DB...")
                    
                    # Logge den Knopfdrueck
                    db, cursor = get_db_connection()
                    if db:
                        log_device_event(cursor, 'BUTTON')
                        db.commit()
                        cursor.close()
                        db.close()
                    
                    # Starte die Logik und erzeuge den Befehl
                    command_to_send = dispense_pills()
                    
                    if command_to_send:
                        # Sende den Befehl (z.B. "PILLS:101") zurueck an den Arduino
                        ser.write(f"{command_to_send}\n".encode('utf-8'))
                        print(f"[{time.strftime('%H:%M:%S')}] [SERIELL] Befehl gesendet.")
                    else:
                        print(f"[{time.strftime('%H:%M:%S')}] [SERIELL] Keine Ausgabe (DB-Fehler oder kein Plan).")
                    
                    print("="*40 + "\n")

            time.sleep(0.1) # Kurze Pause

    except serial.SerialException as e:
        print(f"[FEHLER] Fehler beim Zugriff auf den seriellen Port {SERIAL_PORT}: {e}")
        print("Stellen Sie sicher, dass:")
        print("1. Der Arduino angeschlossen ist.")
        print("2. Der Portname im Skript ('SERIAL_PORT') korrekt ist.")
        print("3. Sie die Berechtigung haben (z.B. 'sudo usermod -a -G dialout pi' und Neustart).")
    except Exception as e:
        print(f"[FEHLER] Ein unerwarteter Fehler ist aufgetreten: {e}")
    finally:
        if ser and ser.is_open:
            ser.close()
            print("[SERIELL] Serielle Verbindung geschlossen.")

if __name__ == "__main__":
    serial_gateway()
