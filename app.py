import os
import fitz
import pytesseract
from PIL import Image
import io
from flask import Flask, render_template, request, jsonify
from flask_sqlalchemy import SQLAlchemy
from groq import Groq
from dotenv import load_dotenv
from werkzeug.utils import secure_filename
from datetime import datetime
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import json

load_dotenv()

pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///chats_v2.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)

class ChatSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(100), nullable=False, default="New Chat")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    messages = db.relationship('ChatMessage', backref='session', lazy=True, cascade="all, delete-orphan")

class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('chat_session.id'), nullable=False)
    sender = db.Column(db.String(50), nullable=False) # 'user', 'bot', 'context'
    text = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

with app.app_context():
    db.create_all()

api_key = os.environ.get("GROQ_API_KEY")
client = Groq(api_key=api_key) if api_key else None

ALLOWED_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

from email.utils import make_msgid, formatdate

def send_email_action(recipient_email, subject, body):
    sender_email = os.environ.get("EMAIL_ADDRESS")
    sender_password = os.environ.get("EMAIL_PASSWORD")
    
    if not sender_email or not sender_password or sender_email == "your_email@gmail.com":
        return "Error: Tell the user that Email credentials are not set in the .env file. They need to set EMAIL_ADDRESS and EMAIL_PASSWORD."
        
    try:
        msg = MIMEMultipart()
        # Formatted 'From' helps avoid spam filters
        msg['From'] = f"AI Chatbot <{sender_email.strip()}>"
        msg['To'] = recipient_email.strip()
        msg['Subject'] = subject
        msg['Date'] = formatdate(localtime=True)
        msg['Message-ID'] = make_msgid()
        msg.attach(MIMEText(body, 'plain'))
        
        server = smtplib.SMTP_SSL('smtp.gmail.com', 465)
        server.login(sender_email.strip(), sender_password.strip())
        text = msg.as_string()
        server.sendmail(sender_email.strip(), recipient_email.strip(), text)
        server.quit()
        return f"Success! The email was sent successfully to {recipient_email}."
    except Exception as e:
        return f"Failed to send email. Error details: {str(e)}"

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/sessions", methods=["GET"])
def get_sessions():
    sessions = ChatSession.query.order_by(ChatSession.created_at.desc()).all()
    return jsonify([{"id": s.id, "title": s.title} for s in sessions])

@app.route("/sessions", methods=["POST"])
def create_session():
    new_session = ChatSession(title="New Chat")
    db.session.add(new_session)
    db.session.commit()
    return jsonify({"id": new_session.id, "title": new_session.title})

@app.route("/sessions/<int:session_id>/messages", methods=["GET"])
def get_messages(session_id):
    messages = ChatMessage.query.filter_by(session_id=session_id).order_by(ChatMessage.timestamp.asc()).all()
    chat_msgs = [{"sender": m.sender, "text": m.text} for m in messages if m.sender in ['user', 'bot']]
    return jsonify(chat_msgs)

@app.route("/upload", methods=["POST"])
def upload():
    session_id = request.form.get("session_id")
    if not session_id:
        return jsonify({"error": "Session ID required"}), 400
        
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400
        
    if file and allowed_file(file.filename):
        filename = secure_filename(file.filename)
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)
        
        extracted_text = ""
        ext = filename.rsplit('.', 1)[1].lower()
        
        try:
            if ext == 'pdf':
                doc = fitz.open(filepath)
                for page in doc:
                    page_text = page.get_text().strip()
                    if not page_text:
                        pix = page.get_pixmap(dpi=150)
                        img_data = pix.tobytes("png")
                        img = Image.open(io.BytesIO(img_data))
                        extracted_text += pytesseract.image_to_string(img) + "\n"
                    else:
                        extracted_text += page_text + "\n"
            elif ext in {'png', 'jpg', 'jpeg'}:
                img = Image.open(filepath)
                extracted_text = pytesseract.image_to_string(img)
            
            pdf_context = extracted_text.strip()
            if not pdf_context:
                return jsonify({"error": "Could not extract any text from the file."}), 400
                
            success_msg = f"System: File '{filename}' processed. Extracted text is now in context."
            
            context_msg = ChatMessage(session_id=session_id, sender='context', text=pdf_context)
            db.session.add(context_msg)
            
            bot_msg = ChatMessage(session_id=session_id, sender='bot', text=success_msg)
            db.session.add(bot_msg)
            
            db.session.commit()
            return jsonify({"message": success_msg})
            
        except Exception as e:
            return jsonify({"error": f"Failed to process file: {str(e)}"}), 500
    else:
        return jsonify({"error": "Invalid file format."}), 400

@app.route("/chat", methods=["POST"])
def chat():
    data = request.json
    user_message = data.get("message")
    session_id = data.get("session_id")
    
    if not user_message or not session_id:
        return jsonify({"error": "Message and Session ID required"}), 400
        
    if not client:
        return jsonify({"error": "Groq API key is not configured."}), 500

    try:
        session = ChatSession.query.get(session_id)
        if not session:
            return jsonify({"error": "Session not found"}), 404

        if session.title == "New Chat":
            session.title = user_message[:25] + ("..." if len(user_message) > 25 else "")
            db.session.commit()
        
        user_msg = ChatMessage(session_id=session_id, sender='user', text=user_message)
        db.session.add(user_msg)
        db.session.commit()

        all_messages = ChatMessage.query.filter_by(session_id=session_id).order_by(ChatMessage.timestamp.asc()).all()
        
        messages_to_send = [{"role": "system", "content": "You are a helpful chatbot assistant. You can send emails if the user asks you to."}]
        
        contexts = [m.text for m in all_messages if m.sender == 'context']
        if contexts:
            full_context = "\n\n".join(contexts)
            truncated_context = full_context[:12000]
            messages_to_send[0]["content"] += f"\n\nHere is document context:\n\n{truncated_context}"
            
        chat_history = [m for m in all_messages if m.sender in ['user', 'bot']]
        
        for msg in chat_history:
            if msg.id != user_msg.id: 
                messages_to_send.append({"role": "assistant" if msg.sender == 'bot' else "user", "content": msg.text})
        
        messages_to_send.append({"role": "user", "content": user_message})

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "send_email",
                    "description": "Send an email to a user with the given subject and body. Call this ONLY if the user explicitly asks to send an email.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "recipient_email": {"type": "string", "description": "The email address of the recipient."},
                            "subject": {"type": "string", "description": "The subject of the email."},
                            "body": {"type": "string", "description": "The content/body of the email."}
                        },
                        "required": ["recipient_email", "subject", "body"]
                    }
                }
            }
        ]

        chat_completion = client.chat.completions.create(
            messages=messages_to_send,
            model="qwen/qwen3.8-27b",
            max_tokens=500,
            tools=tools,
            tool_choice="auto"
        )
        
        response_message = chat_completion.choices[0].message
        
        # Check if the model wants to call a function
        if response_message.tool_calls:
            tool_call = response_message.tool_calls[0]
            if tool_call.function.name == "send_email":
                args = json.loads(tool_call.function.arguments)
                print(f"[ACTION] Sending email to {args.get('recipient_email')}")
                
                # Execute the function
                function_result = send_email_action(
                    recipient_email=args.get("recipient_email"),
                    subject=args.get("subject"),
                    body=args.get("body")
                )
                
                # We must pass the assistant's tool call message back
                messages_to_send.append(response_message)
                
                # Then pass the tool's result
                messages_to_send.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": "send_email",
                    "content": function_result
                })
                
                # Call LLM again to get final conversational response
                final_completion = client.chat.completions.create(
                    messages=messages_to_send,
                    model="qwen/qwen3.8-27b",
                    max_tokens=500
                )
                bot_response = final_completion.choices[0].message.content
            else:
                bot_response = "Error: Unknown function called by AI."
        else:
            bot_response = response_message.content

        bot_msg = ChatMessage(session_id=session_id, sender='bot', text=bot_response)
        db.session.add(bot_msg)
        db.session.commit()
        
        # --- RAG EVALUATION LOGIC ---
        try:
            if os.path.exists("qa_data.json"):
                with open("qa_data.json", "r", encoding="utf-8") as f:
                    qa_data = json.load(f)
                
                matched_expected_answer = None
                for qa in qa_data:
                    if qa.get("question", "").strip().lower() in user_message.strip().lower():
                        matched_expected_answer = qa.get("expected_answer")
                        break
                
                if matched_expected_answer:
                    print("\n" + "="*50)
                    print("         [RAG EVALUATION TRIGGERED]         ")
                    print("="*50)
                    print(f"User Question   : {user_message}")
                    print(f"Expected Answer : {matched_expected_answer}")
                    print(f"Chatbot Answer  : {bot_response}")
                    
                    eval_prompt = f"""
                    You are an impartial evaluator grading a student's answer.
                    Compare the Chatbot's Answer to the Expected Answer.
                    Score the accuracy from 0 to 100.
                    Only output a single integer number (e.g., 85). Do not write anything else.
                    
                    Expected Answer: {matched_expected_answer}
                    Chatbot Answer: {bot_response}
                    """
                    
                    eval_completion = client.chat.completions.create(
                        messages=[{"role": "user", "content": eval_prompt}],
                        model="qwen/qwen3.8-27b",
                        temperature=0,
                        max_tokens=10
                    )
                    
                    score_str = eval_completion.choices[0].message.content.strip()
                    score = ''.join(filter(str.isdigit, score_str))
                    score = score if score else "0"
                    
                    print("-" * 50)
                    print(f"ACCURACY SCORE  : {score}%")
                    print("=" * 50 + "\n")
        except Exception as eval_err:
            print(f"[Evaluation Error]: {eval_err}")
        # ----------------------------

        return jsonify({"response": bot_response, "session_title": session.title})
    
    except Exception as e:
        print(f"Error: {e}")
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(debug=True, port=5000)
