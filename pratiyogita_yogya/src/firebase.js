import { initializeApp } from "firebase/app";
import { getAuth } from "firebase/auth";
import { getFirestore } from "firebase/firestore";

// Your web app's Firebase configuration
const firebaseConfig = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY || "AIzaSyCmsjQj0rGHp6kPCfimBCcRkynChhY7apw",
  authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN || "pratiyogita-yogya.firebaseapp.com",
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID || "pratiyogita-yogya",
  storageBucket: import.meta.env.VITE_FIREBASE_STORAGE_BUCKET || "pratiyogita-yogya.firebasestorage.app",
  messagingSenderId: import.meta.env.VITE_FIREBASE_MESSAGING_SENDER_ID || "1055617472744",
  appId: import.meta.env.VITE_FIREBASE_APP_ID || "1:1055617472744:web:ca1db5bc62e4ed7888115d",
  measurementId: import.meta.env.VITE_FIREBASE_MEASUREMENT_ID || "G-4X5QQ686VH"
};

// Initialize Firebase
const app = initializeApp(firebaseConfig);

// Initialize Firebase Authentication and get a reference to the service
export const auth = getAuth(app);

// Initialize Cloud Firestore and get a reference to the service
export const db = getFirestore(app);
